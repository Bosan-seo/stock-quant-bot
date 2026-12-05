"""
Personal Financial Knowledge & Chart-Vision RAG Engine (v3.0).
Supports:
  - Multi-format document ingestion: .mhtml (with inline chart images), .pdf, .md, .txt, .zip
  - Gemini Vision extraction for chart screenshots embedded inside .mhtml/.pdf documents
  - 768-dim float32 embeddings via `gemini-embedding-001` stored compactly in SQLite WAL DB
  - Vectorized NumPy cosine similarity search + Master Trading Playbook synthesis
"""
import os
import re
import io
import json
import email
import zipfile
import hashlib
import base64
import logging
from email import policy
from typing import Dict, Any, List, Optional, Tuple
import numpy as np
import requests
from bs4 import BeautifulSoup
from PIL import Image
from pypdf import PdfReader

from core.database import (
    get_setting,
    set_setting,
    db_get_knowledge_doc_by_hash,
    db_insert_knowledge_doc,
    db_list_knowledge_docs,
    db_load_all_knowledge_chunks,
)

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "models/gemini-embedding-001"
EMBEDDING_DIM = 768
VISION_MODELS = ["gemini-flash-lite-latest", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]
TEXT_LLM_MODELS = ["gemini-flash-lite-latest", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-2.5-flash-lite"]

_DISCLAIMER_MARKERS = [
    "본 채널에서 공유되는 모든 분석",
    "본 자료는 일반 정보와 교육 목적입니다",
    "개별 자문과 리딩은 제공하지 않으며",
    "글 읽기전 하트, 읽고난 후의 댓글",
]


def _clean_extracted_text(raw_text: str) -> str:
    """Clean whitespace and strip repetitive platform disclaimers."""
    lines = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        if any(marker in s for marker in _DISCLAIMER_MARKERS):
            continue
        lines.append(s)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _resize_image_for_vision(raw_bytes: bytes, max_side: int = 1024) -> Optional[Tuple[str, bytes]]:
    """Validate dimensions (>=350x200), resize if large, and encode to compact PNG/JPEG."""
    try:
        im = Image.open(io.BytesIO(raw_bytes))
        w, h = im.size
        if w < 350 or h < 200:
            return None
        if max(w, h) > max_side:
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGB")
        out = io.BytesIO()
        if im.mode == "RGBA":
            im.save(out, format="PNG", optimize=True)
            return "image/png", out.getvalue()
        im.save(out, format="JPEG", quality=82, optimize=True)
        return "image/jpeg", out.getvalue()
    except Exception:
        return None


def parse_mhtml_bytes(raw_bytes: bytes) -> Tuple[str, List[Tuple[str, bytes]]]:
    """
    Parse an MHTML file into (clean_article_text, unique_chart_images).
    Targets Naver Premium/Blog main content containers to avoid sidebar noise.
    """
    msg = email.message_from_bytes(raw_bytes, policy=policy.default)
    html_parts: List[str] = []
    cid_map: Dict[str, Tuple[str, bytes]] = {}

    for part in msg.walk():
        ctype = part.get_content_type()
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        if ctype == "text/html":
            charset = part.get_content_charset() or "utf-8"
            html_parts.append(payload.decode(charset, errors="replace"))
        elif ctype.startswith("image/") and ctype != "image/gif" and len(payload) >= 12000:
            loc = part.get("Content-Location", "")
            cid = (part.get("Content-ID") or "").strip("<>")
            if loc:
                cid_map[loc] = (ctype, payload)
            if cid:
                cid_map[f"cid:{cid}"] = (ctype, payload)

    if not html_parts:
        return "", []

    best_html = max(html_parts, key=len)
    soup = BeautifulSoup(best_html, "lxml")
    main = soup.select_one(".se-main-container, #dic_area, article, .viewer_main, ._article_content") or soup

    for tag in main(["script", "style", "nav", "header", "footer", "noscript"]):
        tag.decompose()

    raw_text = main.get_text("\n")
    clean_text = _clean_extracted_text(raw_text)

    # Extract deduplicated chart images inside main article container
    seen_hashes = set()
    images: List[Tuple[str, bytes]] = []
    for img_tag in main.find_all("img"):
        src = img_tag.get("src") or img_tag.get("data-src") or ""
        if src in cid_map:
            _, img_raw = cid_map[src]
            h = hashlib.sha256(img_raw).hexdigest()
            if h in seen_hashes:
                continue
            resized = _resize_image_for_vision(img_raw)
            if resized:
                seen_hashes.add(h)
                images.append(resized)

    return clean_text, images


def parse_pdf_bytes(raw_bytes: bytes) -> Tuple[str, List[Tuple[str, bytes]]]:
    """Extract text and embedded images from PDF bytes."""
    reader = PdfReader(io.BytesIO(raw_bytes))
    page_texts: List[str] = []
    seen_hashes = set()
    images: List[Tuple[str, bytes]] = []

    for page in reader.pages:
        txt = page.extract_text() or ""
        if txt.strip():
            page_texts.append(txt.strip())
        try:
            for img_file in getattr(page, "images", []):
                img_raw = img_file.data
                if not img_raw or len(img_raw) < 12000:
                    continue
                h = hashlib.sha256(img_raw).hexdigest()
                if h in seen_hashes:
                    continue
                resized = _resize_image_for_vision(img_raw)
                if resized:
                    seen_hashes.add(h)
                    images.append(resized)
        except Exception:
            pass

    return _clean_extracted_text("\n\n".join(page_texts)), images


def parse_text_bytes(raw_bytes: bytes) -> str:
    """Decode Markdown or plain text with UTF-8/CP949 fallback."""
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            return _clean_extracted_text(raw_bytes.decode(enc))
        except UnicodeDecodeError:
            continue
    return _clean_extracted_text(raw_bytes.decode("utf-8", errors="replace"))


def analyze_doc_images_with_gemini(
    filename: str,
    doc_text: str,
    images: List[Tuple[str, bytes]],
    max_images: int = 12,
    batch_size: int = 4,
) -> List[str]:
    """
    Use Gemini Vision to extract concrete chart patterns, trendline/diagonal rules,
    support/resistance criteria, and annotations from document screenshots.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or not images:
        return []

    target_imgs = images[:max_images]
    context_excerpt = doc_text[:1500]
    insights: List[str] = []

    for start in range(0, len(target_imgs), batch_size):
        batch = target_imgs[start : start + batch_size]
        parts: List[Dict[str, Any]] = [
            {
                "text": (
                    f"당신은 퀀트/기술적 분석 지식 추출 전문가입니다.\n"
                    f"다음은 금융/매매 강의 자료 '{filename}'의 본문 일부와 첨부된 차트 이미지 {len(batch)}장입니다.\n\n"
                    f"[문서 본문 발췌]\n{context_excerpt}\n\n"
                    f"[요청]\n"
                    f"각 차트 이미지에서 글자로 설명된 핵심 매매 기법, 빗각/추세선/채널 작도 기준, "
                    f"이동평균선 배열, 지지·저항 돌파 및 손절 타점을 빠짐없이 구체적인 한국어 문장으로 요약하세요. "
                    f"(장식용 썸네일이나 글자가 없는 단순 배너는 건너뛰세요.)"
                )
            }
        ]
        for mime, img_bytes in batch:
            parts.append({
                "inline_data": {
                    "mime_type": mime,
                    "data": base64.b64encode(img_bytes).decode("ascii"),
                }
            })

        for model in VISION_MODELS:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                payload = {
                    "contents": [{"parts": parts}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 900},
                }
                resp = requests.post(url, json=payload, timeout=30)
                if resp.status_code == 200:
                    cands = resp.json().get("candidates", [])
                    if cands:
                        txt = cands[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                        if txt and len(txt) >= 30:
                            insights.append(f"[{filename} - 차트 이미지 심층 해설]\n{txt}")
                            break
            except Exception as e:
                logger.debug(f"Vision batch note ({filename}, {model}): {e}")
                continue

    return insights


def chunk_text(text: str, max_chars: int = 850, overlap: int = 140) -> List[str]:
    """Split text cleanly into overlapping semantic chunks."""
    if not text or not text.strip():
        return []
    paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
    chunks: List[str] = []
    cur = ""

    for p in paragraphs:
        if len(p) > max_chars:
            # Split overly long paragraph by sentences
            sentences = re.split(r"(?<=[.!?다요음])\s+", p)
            for s in sentences:
                if len(cur) + len(s) + 1 > max_chars and cur:
                    chunks.append(cur.strip())
                    tail = cur[-overlap:] if overlap > 0 else ""
                    cur = (tail + " " + s).strip()
                else:
                    cur = (cur + " " + s).strip() if cur else s
        else:
            if len(cur) + len(p) + 1 > max_chars and cur:
                chunks.append(cur.strip())
                tail = cur[-overlap:] if overlap > 0 else ""
                cur = (tail + "\n" + p).strip()
            else:
                cur = (cur + "\n" + p).strip() if cur else p

    if cur.strip():
        chunks.append(cur.strip())
    return chunks


def embed_texts(texts: List[str]) -> List[Optional[bytes]]:
    """
    Generate normalized 768-dim float32 embedding BLOBs via `gemini-embedding-001`.
    Returns a list of bytes (or None per item on failure).
    """
    if not texts:
        return []
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return [None] * len(texts)

    results: List[Optional[bytes]] = []
    batch_size = 20

    for start in range(0, len(texts), batch_size):
        sub = texts[start : start + batch_size]
        url = f"https://generativelanguage.googleapis.com/v1beta/{EMBEDDING_MODEL}:batchEmbedContents?key={api_key}"
        payload = {
            "requests": [
                {
                    "model": EMBEDDING_MODEL,
                    "content": {"parts": [{"text": t[:2000]}]},
                    "outputDimensionality": EMBEDDING_DIM,
                }
                for t in sub
            ]
        }
        batch_ok = False
        try:
            resp = requests.post(url, json=payload, timeout=20)
            if resp.status_code == 200:
                embs = resp.json().get("embeddings", [])
                if len(embs) == len(sub):
                    for e in embs:
                        vals = e.get("values", [])
                        if vals:
                            arr = np.array(vals, dtype=np.float32)
                            norm = np.linalg.norm(arr)
                            if norm > 0:
                                arr = arr / norm
                            results.append(arr.tobytes())
                        else:
                            results.append(None)
                    batch_ok = True
        except Exception as e:
            logger.debug(f"batchEmbedContents note: {e}")

        if not batch_ok:
            # Single-item fallback
            for t in sub:
                try:
                    u1 = f"https://generativelanguage.googleapis.com/v1beta/{EMBEDDING_MODEL}:embedContent?key={api_key}"
                    r1 = requests.post(
                        u1,
                        json={
                            "model": EMBEDDING_MODEL,
                            "content": {"parts": [{"text": t[:2000]}]},
                            "outputDimensionality": EMBEDDING_DIM,
                        },
                        timeout=12,
                    )
                    if r1.status_code == 200:
                        vals = r1.json().get("embedding", {}).get("values", [])
                        if vals:
                            arr = np.array(vals, dtype=np.float32)
                            norm = np.linalg.norm(arr)
                            if norm > 0:
                                arr = arr / norm
                            results.append(arr.tobytes())
                            continue
                except Exception:
                    pass
                results.append(None)

    return results


def ingest_document_bytes(
    filename: str,
    raw_bytes: bytes,
    analyze_images: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Parse, optionally analyze embedded chart images with Gemini Vision, chunk, embed,
    and persist a document (.mhtml, .pdf, .md, .txt, .zip) into SQLite.
    """
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".zip":
        summary_list = []
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                inner_name = os.path.basename(info.filename)
                inner_ext = os.path.splitext(inner_name)[1].lower()
                if inner_ext in (".mhtml", ".pdf", ".md", ".txt"):
                    res = ingest_document_bytes(
                        inner_name,
                        zf.read(info.filename),
                        analyze_images=analyze_images,
                        force=force,
                    )
                    summary_list.append(res)
        return {
            "status": "zip_processed",
            "filename": filename,
            "files": summary_list,
            "total_ingested": sum(1 for r in summary_list if r.get("status") == "ok"),
        }

    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    if not force:
        existing = db_get_knowledge_doc_by_hash(file_hash)
        if existing:
            return {
                "status": "skipped_duplicate",
                "filename": filename,
                "doc_id": existing["id"],
            }

    images: List[Tuple[str, bytes]] = []
    if ext == ".mhtml":
        text, images = parse_mhtml_bytes(raw_bytes)
    elif ext == ".pdf":
        text, images = parse_pdf_bytes(raw_bytes)
    elif ext in (".md", ".txt"):
        text = parse_text_bytes(raw_bytes)
    else:
        return {"status": "unsupported", "filename": filename}

    if not text and not images:
        return {"status": "empty", "filename": filename}

    text_chunks = chunk_text(text)
    visual_insights: List[str] = []
    if analyze_images and images:
        visual_insights = analyze_doc_images_with_gemini(filename, text, images)

    all_chunk_records: List[Dict[str, Any]] = []
    for c in text_chunks:
        all_chunk_records.append({"chunk_type": "text", "content": f"[{filename}]\n{c}"})
    for vc in visual_insights:
        for vc_part in chunk_text(vc, max_chars=900, overlap=100):
            all_chunk_records.append({"chunk_type": "visual_chart", "content": vc_part})

    embeddings = embed_texts([r["content"] for r in all_chunk_records])
    for rec, emb in zip(all_chunk_records, embeddings):
        rec["embedding"] = emb

    summary = (visual_insights[0][:250] if visual_insights else text[:250]).replace("\n", " ")
    doc_id = db_insert_knowledge_doc(
        filename=filename,
        file_type=ext.lstrip("."),
        file_hash=file_hash,
        char_count=len(text),
        image_count=len(images),
        summary=summary,
        chunks=all_chunk_records,
    )

    return {
        "status": "ok",
        "filename": filename,
        "doc_id": doc_id,
        "char_count": len(text),
        "image_count": len(images),
        "visual_insights": len(visual_insights),
        "chunk_count": len(all_chunk_records),
    }


def rebuild_trading_playbook() -> str:
    """
    Synthesize a compact Master Trading Playbook from all stored knowledge documents
    and store it in `settings['trading_playbook']`.
    """
    docs = db_list_knowledge_docs()
    if not docs:
        return ""

    chunks = db_load_all_knowledge_chunks()
    # Sample representative chunks (prioritize visual_chart + first text chunk of each doc)
    snippets: List[str] = []
    seen_docs = set()
    for ch in chunks:
        if ch["chunk_type"] == "visual_chart" and len(snippets) < 18:
            snippets.append(ch["content"][:450])
        elif ch["doc_id"] not in seen_docs:
            seen_docs.add(ch["doc_id"])
            snippets.append(ch["content"][:450])

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key and snippets:
        joined = "\n---\n".join(snippets[:25])
        prompt = (
            "당신은 퀀트/기술적 분석 수석 전략가입니다.\n"
            "아래는 사용자가 수집한 실전 매매 자료(빗각, 채널링, 이동평균선 매매법, 차트 해부학, 지지/저항, 세력 패턴, 매크로, 투자 심리)의 발췌본입니다.\n"
            "이 자료들의 핵심 매매 원칙과 차트 판독 규칙을 종목 분석 시 프롬프트에 바로 적용할 수 있도록 "
            "6개 카테고리(1.매크로/추세 2.빗각/채널 3.이동평균선 4.지지/저항 5.거래량/세력 6.손절/심리)로 "
            "총 1,200자 이내의 정밀한 '개인 트레이딩 플레이북'으로 요약하세요.\n\n"
            f"{joined}"
        )
        for model in TEXT_LLM_MODELS:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                resp = requests.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1200}},
                    timeout=25,
                )
                if resp.status_code == 200:
                    cands = resp.json().get("candidates", [])
                    if cands:
                        pb = cands[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                        if pb and len(pb) >= 100:
                            set_setting("trading_playbook", pb)
                            return pb
            except Exception as e:
                logger.debug(f"Playbook synthesis note ({model}): {e}")

    fallback_pb = "\n".join(f"- {d['filename']}: {d.get('summary', '')[:120]}" for d in docs[:15])
    set_setting("trading_playbook", fallback_pb)
    return fallback_pb


def get_trading_playbook() -> str:
    """Return stored Master Trading Playbook from SQLite settings."""
    return get_setting("trading_playbook", "") or ""


def search_knowledge(query: str, top_k: int = 5) -> List[Dict[str, Any]]:
    """
    Search stored knowledge_chunks using vectorized cosine similarity (NumPy)
    with keyword-overlap fallback if embeddings are unavailable.
    """
    chunks = db_load_all_knowledge_chunks()
    if not chunks:
        return []

    q_blobs = embed_texts([query])
    q_blob = q_blobs[0] if q_blobs else None

    scored: List[Tuple[float, Dict[str, Any]]] = []
    if q_blob is not None:
        q_vec = np.frombuffer(q_blob, dtype=np.float32)
        for ch in chunks:
            emb = ch.get("embedding")
            if emb and len(emb) == len(q_blob):
                c_vec = np.frombuffer(emb, dtype=np.float32)
                sim = float(np.dot(q_vec, c_vec))
                # Slight boost for chart-vision insights and exact filename/keyword matches
                if ch.get("chunk_type") == "visual_chart":
                    sim += 0.02
                scored.append((sim, ch))

    if not scored:
        # Keyword overlap fallback
        tokens = [t.lower() for t in re.split(r"\s+", query) if len(t) >= 2]
        for ch in chunks:
            low = ch["content"].lower()
            hits = sum(1 for t in tokens if t in low)
            scored.append((float(hits), ch))

    scored.sort(key=lambda x: x[0], reverse=True)
    results = []
    for score, ch in scored[:top_k]:
        results.append({
            "filename": ch["filename"],
            "chunk_type": ch["chunk_type"],
            "content": ch["content"],
            "score": round(score, 4),
        })
    return results


def answer_knowledge_question(question: str) -> str:
    """Answer user's Q&A strictly grounded in their uploaded financial documents."""
    docs = db_list_knowledge_docs()
    if not docs:
        return (
            "📚 **학습된 금융 자료가 아직 없습니다.**\n"
            "텔레그램 채팅창에 `.mhtml`, `.pdf`, `.md`, `.txt`, `.zip` 파일을 바로 첨부해 전송하시면 즉시 학습합니다!"
        )

    hits = search_knowledge(question, top_k=6)
    playbook = get_trading_playbook()
    context_blocks = "\n\n---\n\n".join(
        f"[출처: {h['filename']} | 유형: {h['chunk_type']} | 유사도: {h['score']}]\n{h['content']}"
        for h in hits
    )

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return f"📚 **[관련 자료 발췌]**\n\n{context_blocks[:3000]}"

    prompt = (
        "당신은 사용자의 개인 금융 지식 베이스(RAG)를 전담하는 리서치 어시스턴트입니다.\n"
        "반드시 아래 제공된 [검색된 사용자 자료]와 [트레이딩 플레이북]의 내용만을 근거로 질문에 답변하세요.\n"
        "답변 시 참조한 파일명을 `[출처: 파일명]` 형식으로 명확히 표기하고, 실전 적용 포인트를 구조화해 한국어로 작성하세요.\n\n"
        f"[사용자 질문]\n{question}\n\n"
        f"[트레이딩 플레이북 요약]\n{playbook[:1000]}\n\n"
        f"[검색된 사용자 자료 Top 6]\n{context_blocks}"
    )

    for model in TEXT_LLM_MODELS:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            resp = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.15, "maxOutputTokens": 1200}},
                timeout=20,
            )
            if resp.status_code == 200:
                cands = resp.json().get("candidates", [])
                if cands:
                    ans = cands[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                    if ans:
                        src_files = list(dict.fromkeys(h["filename"] for h in hits[:4]))
                        src_line = ", ".join(f"`{s}`" for s in src_files)
                        return f"📚 **[내 금융자료 지식 검색 답변]**\n\n{ans}\n\n🔎 *참조 문서: {src_line}*"
        except Exception as e:
            logger.debug(f"RAG Q&A note ({model}): {e}")
            continue

    return f"📚 **[관련 자료 발췌 (AI 요약 지연 폴백)]**\n\n{context_blocks[:3000]}"


def format_knowledge_docs_summary() -> str:
    """Format list of all learned documents in SQLite."""
    docs = db_list_knowledge_docs()
    if not docs:
        return (
            "📚 **[학습된 내 금융자료 목록]**\n"
            + "-" * 35
            + "\n• 아직 등록된 자료가 없습니다.\n"
            + "• `.mhtml`, `.pdf`, `.md`, `.txt`, `.zip` 파일을 이 채팅창에 바로 전송해 학습시키세요!"
        )

    total_chunks = sum(d.get("chunk_count", 0) for d in docs)
    total_imgs = sum(d.get("image_count", 0) for d in docs)
    lines = [
        f"📚 **[내 금융자료 지식 베이스 현황]**",
        f"• 총 학습 문서: **{len(docs)}개** | 총 지식 청크: **{total_chunks}개** | 차트 이미지: **{total_imgs}장**",
        "-" * 35,
    ]
    for d in docs:
        lines.append(
            f"• `{d['filename']}` ({d['file_type'].upper()}, `{d['char_count']:,}자`, 이미지 `{d['image_count']}장`, 청크 `{d['chunk_count']}개`)"
        )

    pb = get_trading_playbook()
    if pb:
        lines.append("\n🧠 **[통합 트레이딩 플레이북 요약 (적용 중)]**")
        lines.append(pb[:700] + ("..." if len(pb) > 700 else ""))

    lines.append("\n💡 *질문: `/ask 빗각의 절대원칙이 뭐야?` | 추가 학습: 파일을 채팅창에 그대로 전송*")
    return "\n".join(lines)
