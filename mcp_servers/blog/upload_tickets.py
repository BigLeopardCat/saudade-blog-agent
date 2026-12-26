"""Signed single-use multipart upload tickets & direct binary upload router (`/mcp/uploads/*`).

Provides industry-standard binary file upload for cloud MCP clients (Gemini, Claude, ChatGPT)
without Base64 JSON-RPC bloat:
- `GET  /mcp/uploads/{ticket_id}?sig=...`  -> Mobile/desktop drag-drop & Ctrl+V paste upload page.
- `POST /mcp/uploads/{ticket_id}?sig=...`  -> Raw `multipart/form-data` upload consuming ticket.
- `POST /mcp/uploads/direct`               -> Bearer/OAuth-authenticated direct multipart upload.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from langchain_core.runnables import RunnableConfig

from agent.v2.steward.models import LedgerEntry
from config.settings import settings
from mcp_servers.blog.oauth import _check_window_limit, _client_ip, _record_window_event

logger = logging.getLogger(__name__)
mcp_upload_router = APIRouter(tags=["mcp-uploads"])

UPLOAD_TICKET_TTL_S = 900  # 15 minutes
DIRECT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MiB matching Rust IMAGE_MAX_BYTES
_MAX_INMEM_TICKETS = 256
_BAD_TICKET_WINDOW_S = 300.0
_BAD_TICKET_MAX = 20

_BAD_TICKET_FAILURES: dict[str, list[float]] = {}
_TICKETS: dict[str, UploadTicket] = {}
_TICKET_POOL: Any | None = None
_TICKET_TABLE_READY = False

_PG_TICKET_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS mcp_upload_tickets (
        ticket_id    TEXT PRIMARY KEY,
        owner_uid    INTEGER NOT NULL,
        storage      TEXT NOT NULL,
        folder_id    INTEGER,
        display_name TEXT NOT NULL DEFAULT '',
        description  TEXT NOT NULL DEFAULT '',
        favorite     BOOLEAN NOT NULL DEFAULT FALSE,
        article_id   INTEGER,
        cover_fit    TEXT NOT NULL DEFAULT 'cover',
        status       TEXT NOT NULL DEFAULT 'pending',
        expires_at   TIMESTAMPTZ NOT NULL,
        result_json  JSONB
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS mcp_upload_tickets_exp_idx
        ON mcp_upload_tickets (expires_at)
    """,
)


@dataclass
class UploadTicket:
    ticket_id: str
    owner_uid: int
    storage: Literal["local", "r2"]
    folder_id: int | None
    display_name: str
    description: str
    favorite: bool
    article_id: int | None
    cover_fit: Literal["cover", "contain"]
    status: Literal["pending", "completed"]
    expires_at: float
    result: dict[str, Any] | None = None


def configure_upload_ticket_pool(pool: Any | None) -> None:
    """Attach (or detach) the shared PostgreSQL pool for durable upload tickets."""
    global _TICKET_POOL, _TICKET_TABLE_READY
    _TICKET_POOL = pool
    _TICKET_TABLE_READY = False


async def setup_upload_ticket_table() -> None:
    """Ensure `mcp_upload_tickets` exists when PostgreSQL is configured."""
    global _TICKET_TABLE_READY
    pool = _TICKET_POOL
    if pool is None or _TICKET_TABLE_READY:
        return
    async with pool.connection() as conn:
        for stmt in _PG_TICKET_SCHEMA:
            await conn.execute(stmt.strip())
    _TICKET_TABLE_READY = True


def reset_upload_ticket_state() -> None:
    """Clear in-memory upload ticket state (unit test isolation)."""
    _TICKETS.clear()
    _BAD_TICKET_FAILURES.clear()
    configure_upload_ticket_pool(None)


def _ticket_signing_secret() -> str:
    return (settings.mcp_oauth_signing_secret or settings.mcp_blog_api_token or "").strip()


def sign_upload_ticket(ticket_id: str) -> str:
    secret = _ticket_signing_secret()
    if not secret:
        return ""
    return hmac.new(
        secret.encode("utf-8"),
        f"mcp-upload:{ticket_id}".encode(),
        hashlib.sha256,
    ).hexdigest()[:32]


def verify_upload_ticket_sig(ticket_id: str, sig: str) -> bool:
    expected = sign_upload_ticket(ticket_id)
    return bool(expected and sig) and hmac.compare_digest(expected, sig.strip())


def upload_ticket_url(ticket_id: str) -> str:
    sig = sign_upload_ticket(ticket_id)
    base = (settings.public_base_url or "https://saudade.site").strip().rstrip("/")
    return f"{base}/mcp/uploads/{ticket_id}?sig={sig}"


def _prune_inmem_tickets() -> None:
    now = time.time()
    for tid in [k for k, v in _TICKETS.items() if v.expires_at + 3600 < now]:
        _TICKETS.pop(tid, None)
    while len(_TICKETS) >= _MAX_INMEM_TICKETS:
        _TICKETS.pop(next(iter(_TICKETS)), None)


async def create_upload_ticket(
    *,
    owner_uid: int,
    storage: Literal["local", "r2"] = "local",
    folder_id: int | None = None,
    display_name: str = "",
    description: str = "",
    favorite: bool = False,
    article_id: int | None = None,
    cover_fit: Literal["cover", "contain"] = "cover",
) -> UploadTicket:
    """Create and persist a single-use signed upload ticket valid for 15 minutes."""
    _prune_inmem_tickets()
    ticket = UploadTicket(
        ticket_id=f"upl_{secrets.token_hex(12)}",
        owner_uid=owner_uid,
        storage=storage,
        folder_id=folder_id,
        display_name=display_name.strip()[:120],
        description=description.strip()[:500],
        favorite=bool(favorite),
        article_id=article_id,
        cover_fit=cover_fit,
        status="pending",
        expires_at=time.time() + UPLOAD_TICKET_TTL_S,
        result=None,
    )
    _TICKETS[ticket.ticket_id] = ticket
    pool = _TICKET_POOL
    if pool is not None:
        try:
            if not _TICKET_TABLE_READY:
                await setup_upload_ticket_table()
            async with pool.connection() as conn:
                await conn.execute(
                    """
                    INSERT INTO mcp_upload_tickets (
                        ticket_id, owner_uid, storage, folder_id, display_name,
                        description, favorite, article_id, cover_fit, status, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', to_timestamp(%s))
                    """,
                    (
                        ticket.ticket_id,
                        ticket.owner_uid,
                        ticket.storage,
                        ticket.folder_id,
                        ticket.display_name,
                        ticket.description,
                        ticket.favorite,
                        ticket.article_id,
                        ticket.cover_fit,
                        ticket.expires_at,
                    ),
                )
        except Exception:  # noqa: BLE001
            logger.warning("[mcp.upload] failed to persist upload ticket", exc_info=True)
    return ticket


def _row_to_ticket(row: tuple[Any, ...]) -> UploadTicket:
    raw_res = row[11]
    if isinstance(raw_res, str):
        try:
            raw_res = json.loads(raw_res)
        except ValueError:
            raw_res = None
    storage: Literal["local", "r2"] = "r2" if str(row[2]) == "r2" else "local"
    fit: Literal["cover", "contain"] = "contain" if str(row[8]) == "contain" else "cover"
    status: Literal["pending", "completed"] = (
        "completed" if str(row[9]) == "completed" else "pending"
    )
    exp_val = row[10]
    exp_epoch = exp_val.timestamp() if hasattr(exp_val, "timestamp") else float(exp_val)
    return UploadTicket(
        ticket_id=str(row[0]),
        owner_uid=int(row[1]),
        storage=storage,
        folder_id=int(row[3]) if row[3] is not None else None,
        display_name=str(row[4] or ""),
        description=str(row[5] or ""),
        favorite=bool(row[6]),
        article_id=int(row[7]) if row[7] is not None else None,
        cover_fit=fit,
        status=status,
        expires_at=exp_epoch,
        result=raw_res if isinstance(raw_res, dict) else None,
    )


async def get_upload_ticket(ticket_id: str) -> UploadTicket | None:
    """Load an upload ticket from PostgreSQL (or in-memory cache)."""
    pool = _TICKET_POOL
    if pool is not None:
        try:
            if not _TICKET_TABLE_READY:
                await setup_upload_ticket_table()
            async with pool.connection() as conn:
                cur = await conn.execute(
                    """
                    SELECT ticket_id, owner_uid, storage, folder_id, display_name,
                           description, favorite, article_id, cover_fit, status,
                           expires_at, result_json
                    FROM mcp_upload_tickets
                    WHERE ticket_id = %s
                    """,
                    (ticket_id,),
                )
                row = await cur.fetchone()
            if row is not None:
                ticket = _row_to_ticket(row)
                _TICKETS[ticket_id] = ticket
                return ticket
        except Exception:  # noqa: BLE001
            logger.warning("[mcp.upload] failed to read upload ticket", exc_info=True)
    return _TICKETS.get(ticket_id)


async def mark_ticket_completed(ticket: UploadTicket, result: dict[str, Any]) -> None:
    ticket.status = "completed"
    ticket.result = result
    _TICKETS[ticket.ticket_id] = ticket
    pool = _TICKET_POOL
    if pool is not None:
        try:
            if not _TICKET_TABLE_READY:
                await setup_upload_ticket_table()
            async with pool.connection() as conn:
                await conn.execute(
                    """
                    UPDATE mcp_upload_tickets
                    SET status = 'completed', result_json = %s::jsonb
                    WHERE ticket_id = %s
                    """,
                    (json.dumps(result, ensure_ascii=False), ticket.ticket_id),
                )
        except Exception:  # noqa: BLE001
            logger.warning("[mcp.upload] failed to update completed ticket", exc_info=True)


def _render_upload_page(ticket: UploadTicket, sig: str) -> str:
    esc_tid = html.escape(ticket.ticket_id)
    esc_sig = html.escape(sig)
    storage_label = "Cloudflare R2 图床" if ticket.storage == "r2" else "本站本地图库"
    badges = [f"存储：{storage_label}"]
    if ticket.folder_id and ticket.folder_id > 0:
        badges.append(f"相册目录：#{ticket.folder_id}")
    if ticket.display_name:
        badges.append(f"标题：{ticket.display_name}")
    if ticket.article_id:
        badges.append(f"自动设为文章 #{ticket.article_id} 封面（{ticket.cover_fit}）")
    badge_html = "".join(
        f'<span class="badge">{html.escape(b)}</span>' for b in badges
    )
    if ticket.status == "completed" and ticket.result:
        url = html.escape(str(ticket.result.get("url") or ""))
        md = html.escape(str(ticket.result.get("markdown") or ""))
        img_id = html.escape(str(ticket.result.get("image_id") or ""))
        body = (
            f'<div class="done"><h2>已完成上传（图片 #{img_id}）</h2>'
            f'<img src="{url}" alt="uploaded" class="preview">'
            f'<p class="hint">URL：<code>{url}</code></p>'
            f'<p class="hint">Markdown：<code>{md}</code></p>'
            "<p>现在可以返回 Gemini 继续对话，说「传好了」即可自动读取结果。</p></div>"
        )
    else:
        body = (
            f'<div class="badges">{badge_html}</div>'
            '<label class="dropzone" id="dz" for="fileInput">'
            '<input id="fileInput" type="file" '
            'accept="image/png,image/jpeg,image/webp,image/gif,image/avif,image/bmp" hidden>'
            '<div class="dz-title">点击选图 / 拖拽图片 / 直接 Ctrl+V 粘贴</div>'
            '<div class="dz-sub">支持 PNG / JPEG / WebP / GIF / AVIF（最高 20 MiB）</div>'
            "</label>"
            '<div id="status" class="status"></div>'
            '<div id="result" class="done" style="display:none"></div>'
            "<script>"
            f"const postUrl='/mcp/uploads/{esc_tid}?sig={esc_sig}';"
            "const dz=document.getElementById('dz'),fi=document.getElementById('fileInput');"
            "const st=document.getElementById('status'),rs=document.getElementById('result');"
            "let busy=false;"
            "async function uploadFile(file){"
            "if(!file||busy)return;busy=true;st.textContent='正在上传并写入博客图库...';"
            "st.className='status';"
            "const fd=new FormData();fd.append('file',file,file.name||'image.png');"
            "try{const r=await fetch(postUrl,{method:'POST',body:fd});"
            "const d=await r.json();"
            "if(!r.ok||!d.ok){throw new Error(d.error||d.message||('HTTP '+r.status));}"
            "dz.style.display='none';st.textContent='';rs.style.display='block';"
            "rs.innerHTML='<h2>上传成功（图片 #'+(d.image_id||'')+'）</h2>'"
            "+'<img class=\"preview\" src=\"'+d.url+'\" alt=\"preview\">'"
            "+'<p class=\"hint\">URL：<code>'+d.url+'</code></p>'"
            "+'<p class=\"hint\">Markdown：<code>'+d.markdown+'</code></p>'"
            "+(d.done&&d.done.length?'<p class=\"hint\">已自动完成：'+d.done.join('、')+'</p>':'')"
            "+'<p><strong>请返回 Gemini 回复「传好了」继续后续操作。</strong></p>';"
            "}catch(e){busy=false;st.className='status err';"
            "st.textContent='上传失败：'+e.message;}}"
            "fi.addEventListener('change',()=>uploadFile(fi.files&&fi.files[0]));"
            "dz.addEventListener('dragover',e=>{e.preventDefault();dz.classList.add('over');});"
            "dz.addEventListener('dragleave',()=>dz.classList.remove('over'));"
            "dz.addEventListener('drop',e=>{e.preventDefault();dz.classList.remove('over');"
            "uploadFile(e.dataTransfer&&e.dataTransfer.files[0]);});"
            "window.addEventListener('paste',e=>{"
            "const items=(e.clipboardData&&e.clipboardData.items)||[];"
            "for(const it of items){if(it.type&&it.type.startsWith('image/')){"
            "uploadFile(it.getAsFile());break;}}});"
            "</script>"
        )
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>上传图片至 Saudade 博客图库</title><style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#f8fafc;"
        "color:#0f172a;display:flex;justify-content:center;align-items:center;min-height:100vh;"
        "margin:0;padding:16px;box-sizing:border-box}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:18px;padding:26px;"
        "max-width:480px;width:100%;box-shadow:0 12px 32px rgba(15,23,42,.08)}"
        "h1{font-size:20px;margin:0 0 8px}h2{font-size:17px;margin:0 0 12px;color:#047857}"
        ".badges{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 16px}"
        ".badge{background:#f1f5f9;color:#334155;font-size:12px;padding:4px 10px;"
        "border-radius:999px;font-weight:600}"
        ".dropzone{display:flex;flex-direction:column;align-items:center;justify-content:center;"
        "border:2px dashed #94a3b8;border-radius:14px;padding:34px 18px;text-align:center;"
        "cursor:pointer;transition:.15s;background:#f8fafc}"
        ".dropzone:hover,.dropzone.over{border-color:#0f766e;background:#f0fdfa}"
        ".dz-title{font-size:15px;font-weight:700;color:#0f172a;margin-bottom:6px}"
        ".dz-sub{font-size:12px;color:#64748b}"
        ".status{margin-top:14px;font-size:13px;color:#0f766e;font-weight:600}"
        ".status.err{color:#dc2626}"
        ".preview{max-width:100%;max-height:240px;border-radius:10px;border:1px solid #e2e8f0;"
        "margin:8px 0 12px;display:block}"
        ".hint{font-size:12px;color:#475569;word-break:break-all;margin:6px 0}"
        "code{background:#f1f5f9;padding:2px 6px;border-radius:6px}"
        "</style></head><body><div class='card'>"
        f"<h1>上传图片至博客图库</h1>{body}</div></body></html>"
    )


def _page_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
    }


async def _record_upload_audit(
    request: Request,
    *,
    uid: int,
    action_label: str,
    summary: str,
) -> None:
    from mcp_servers.blog.http_router import _get_mcp_server

    mcp_server = _get_mcp_server(request)
    try:
        await mcp_server._store.append_ledger(
            LedgerEntry(
                owner_uid=uid,
                trigger_type="manual",
                category="content",
                autonomy_level="L1",
                summary=f"[MCP] {summary[:180]}",
                action_taken=action_label,
            )
        )
    except Exception:  # noqa: BLE001
        logger.debug("[mcp.upload] audit log write skipped", exc_info=True)


async def _validate_ticket_request(
    request: Request, ticket_id: str
) -> tuple[UploadTicket | None, int, str]:
    ip = _client_ip(request)
    if not _check_window_limit(
        _BAD_TICKET_FAILURES, ip, window_s=_BAD_TICKET_WINDOW_S, max_events=_BAD_TICKET_MAX
    ):
        return None, 429, "请求过于频繁，请稍后再试。"
    sig = (request.query_params.get("sig") or "").strip()
    if not verify_upload_ticket_sig(ticket_id, sig):
        _record_window_event(_BAD_TICKET_FAILURES, ip, window_s=_BAD_TICKET_WINDOW_S)
        return None, 403, "上传链接签名无效。"
    ticket = await get_upload_ticket(ticket_id)
    if ticket is None:
        _record_window_event(_BAD_TICKET_FAILURES, ip, window_s=_BAD_TICKET_WINDOW_S)
        return None, 404, "上传链接不存在或已被清理。"
    if ticket.status != "completed" and time.time() > ticket.expires_at:
        return None, 410, "上传链接已过期（超过 15 分钟），请在 Gemini 重新获取新链接。"
    return ticket, 200, ""


@mcp_upload_router.get("/mcp/uploads/{ticket_id}")
async def upload_ticket_page(ticket_id: str, request: Request) -> HTMLResponse:
    """Render mobile/desktop drag-drop & Ctrl+V paste upload page for a signed ticket."""
    ticket, status_code, err = await _validate_ticket_request(request, ticket_id)
    if ticket is None:
        return HTMLResponse(err, status_code=status_code, headers=_page_headers())
    sig = (request.query_params.get("sig") or "").strip()
    return HTMLResponse(_render_upload_page(ticket, sig), headers=_page_headers())


@mcp_upload_router.post("/mcp/uploads/direct")
async def upload_direct_multipart(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    storage: Annotated[Literal["local", "r2"], Form()] = "local",
    folder_id: Annotated[int | None, Form()] = None,
    display_name: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    favorite: Annotated[bool, Form()] = False,
    article_id: Annotated[int | None, Form()] = None,
    cover_fit: Annotated[Literal["cover", "contain"], Form()] = "cover",
) -> JSONResponse:
    """Bearer/OAuth-authenticated standard `multipart/form-data` binary upload endpoint."""
    from mcp_servers.blog.http_router import _get_mcp_server, _verify_bearer
    from mcp_servers.blog.upload_tool import upload_binary_to_gallery

    auth_err = _verify_bearer(request)
    if auth_err is not None:
        return auth_err
    mcp_server = _get_mcp_server(request)
    if mcp_server._policy in {"read_only", "readonly"}:
        return JSONResponse(
            status_code=403,
            content={"ok": False, "error": "当前 MCP 策略为只读模式，禁止上传图片。"},
        )
    raw = await file.read(DIRECT_MAX_UPLOAD_BYTES + 1)
    if not raw or len(raw) > DIRECT_MAX_UPLOAD_BYTES:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "图片为空或超过 20 MiB 上限。"},
        )
    tok = await mcp_server._token_provider.get_token()
    uid = mcp_server._token_provider.admin_uid
    cfg: RunnableConfig = {"configurable": {"delegation_token": tok, "uid": uid}}
    result = await upload_binary_to_gallery(
        mcp_server._client,
        raw_bytes=raw,
        filename=file.filename or "",
        storage=storage,
        folder_id=folder_id,
        display_name=display_name,
        description=description,
        favorite=favorite,
        article_id=article_id,
        cover_fit=cover_fit,
        config=cfg,
    )
    if not result["ok"]:
        return JSONResponse(status_code=400, content=result, headers=_page_headers())
    await _record_upload_audit(
        request,
        uid=uid,
        action_label="mcp_upload_direct",
        summary=f"直传图片 #{result.get('image_id') or '?'} ({result.get('storage')})",
    )
    return JSONResponse(status_code=200, content=result, headers=_page_headers())


@mcp_upload_router.post("/mcp/uploads/{ticket_id}")
async def upload_by_ticket(
    ticket_id: str,
    request: Request,
    file: Annotated[UploadFile, File(...)],
) -> JSONResponse:
    """Consume a signed upload ticket via raw `multipart/form-data` (browser or curl)."""
    from mcp_servers.blog.http_router import _get_mcp_server
    from mcp_servers.blog.upload_tool import upload_binary_to_gallery

    ticket, status_code, err = await _validate_ticket_request(request, ticket_id)
    if ticket is None:
        return JSONResponse(status_code=status_code, content={"ok": False, "error": err})
    if ticket.status == "completed":
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": "该上传链接已使用过，请返回 Gemini 查看结果或重新生成。",
            },
        )
    raw = await file.read(DIRECT_MAX_UPLOAD_BYTES + 1)
    if not raw or len(raw) > DIRECT_MAX_UPLOAD_BYTES:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "图片为空或超过 20 MiB 上限。"},
        )
    mcp_server = _get_mcp_server(request)
    tok = await mcp_server._token_provider.get_token()
    cfg: RunnableConfig = {"configurable": {"delegation_token": tok, "uid": ticket.owner_uid}}
    result = await upload_binary_to_gallery(
        mcp_server._client,
        raw_bytes=raw,
        filename=file.filename or "",
        storage=ticket.storage,
        folder_id=ticket.folder_id,
        display_name=ticket.display_name,
        description=ticket.description,
        favorite=ticket.favorite,
        article_id=ticket.article_id,
        cover_fit=ticket.cover_fit,
        config=cfg,
    )
    if not result["ok"]:
        return JSONResponse(status_code=400, content=result, headers=_page_headers())
    await mark_ticket_completed(ticket, result)
    await _record_upload_audit(
        request,
        uid=ticket.owner_uid,
        action_label=f"mcp_upload_ticket({ticket_id})",
        summary=f"票据上传图片 #{result.get('image_id') or '?'} ({result.get('storage')})",
    )
    return JSONResponse(
        status_code=200,
        content={"ticket_id": ticket_id, **result},
        headers=_page_headers(),
    )
