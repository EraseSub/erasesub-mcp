"""EraseSub MCP Server (stdio, JSON-RPC 2.0, stdlib-only — zero third-party deps).

Bridges AI clients (Claude Desktop, Claude Code, Cursor, Antigravity, Windsurf,
Codex, etc.) to EraseSub (https://erasesub.com).
- Checks isolated Business API balance (`esk_...` API keys).
- Removes hardcoded subtitles (and optional editing text overlays) from local
  videos, entire folders, or public URLs using chunked or Cloudflare R2
  presigned multipart uploads (with required Content-Type signing header).
- Supports AI-guided visual frame inspection + region selection (up to 5 boxes,
  with optional timestamps) and free first redo.
- Full Subtitle Translation & Drama Studio workflow: on-screen OCR extraction,
  Voice ASR transcription with speaker diarization, OCR+ASR dual-source fusion,
  cross-episode rolling glossary & cloud project sync, 32+ language translation,
  styled single/bilingual MP4 burn-in, UTF-8 SRT export, and one-stop
  `translate_video` orchestration.
- Includes built-in AI-to-Human Support escalation (`contact_support` and
  `get_support_messages`) so AI agents can immediately report issues or read
  replies from EraseSub support.

Policy note:
- Only process videos you own or are licensed to edit.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL_VERSION = '2024-11-05'
SERVER_INFO = {'name': 'erasesub-mcp', 'version': '1.1.0'}
VIDEO_SUFFIXES = {'.mp4', '.mov', '.m4v'}
PART_CONTENT_TYPE = 'application/octet-stream'
MAX_REGION_BOXES = 5

LANG_NAMES = {
    'en-US': 'English (US)', 'en-GB': 'English (UK)', 'en': 'English',
    'zh-Hans': 'Simplified Chinese', 'zh-Hant': 'Traditional Chinese', 'zh': 'Chinese',
    'es-419': 'Spanish (Latin America)', 'es-ES': 'Spanish (Spain)', 'es': 'Spanish',
    'pt-BR': 'Portuguese (Brazil)', 'pt-PT': 'Portuguese (Portugal)', 'pt': 'Portuguese',
    'ar': 'Arabic', 'fr': 'French', 'de': 'German', 'ja': 'Japanese', 'ko': 'Korean',
    'id': 'Indonesian', 'th': 'Thai', 'vi': 'Vietnamese', 'ru': 'Russian',
    'it': 'Italian', 'tr': 'Turkish', 'ms': 'Malay', 'tl': 'Filipino',
    'hi': 'Hindi', 'pl': 'Polish', 'nl': 'Dutch', 'uk': 'Ukrainian',
    'el': 'Greek', 'sv': 'Swedish', 'ro': 'Romanian', 'cs': 'Czech',
}

BURN_PRESETS = ['viral-yellow', 'clean-white', 'cinema-box', 'rtl-arabic']


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f'HTTP {status}: {message}')
        self.status = status
        self.message = message


class _StripAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization header when redirected to a different host (e.g. Cloudflare R2)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlsplit(req.full_url).netloc
        new_host = urllib.parse.urlsplit(newurl).netloc
        if old_host != new_host:
            new_req.remove_header('Authorization')
        return new_req


_OPENER = urllib.request.build_opener(_StripAuthRedirect())


def _lang_display(code: str) -> str:
    c = str(code or '').strip()
    return LANG_NAMES.get(c) or LANG_NAMES.get(c.split('-')[0].lower()) or c or 'English'


def _srt_time(seconds: float) -> str:
    ms = max(0, int(round(float(seconds or 0.0) * 1000)))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    rem = ms % 1000
    return f'{h:02d}:{m:02d}:{s:02d},{rem:03d}'


def _parse_srt_time(raw: str) -> float:
    m = re.match(r'\s*(\d+):(\d+):(\d+)[,.](\d+)\s*', str(raw or ''))
    if not m:
        return 0.0
    h, mi, s, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4).ljust(3, '0')[:3])
    return round(h * 3600 + mi * 60 + s + ms / 1000.0, 3)


def parse_srt(content: str) -> list:
    blocks = re.split(r'\r?\n\s*\r?\n', str(content or '').lstrip('\ufeff').strip())
    cues = []
    for blk in blocks:
        lines = [ln.rstrip('\r') for ln in blk.splitlines() if ln.strip() != '']
        if not lines:
            continue
        t_idx = next((i for i, ln in enumerate(lines) if '-->' in ln), -1)
        if t_idx < 0:
            continue
        parts = lines[t_idx].split('-->')
        if len(parts) != 2:
            continue
        start = _parse_srt_time(parts[0])
        end = max(start + 0.25, _parse_srt_time(parts[1]))
        text = '\n'.join(lines[t_idx + 1:]).strip()
        if not text:
            continue
        cues.append({
            'id': len(cues) + 1,
            'start': start,
            'end': end,
            'src': text,
            'tr': {},
        })
    return cues


def _cue_target_text(cue: dict, target_lang: str = None) -> str:
    tr = cue.get('tr')
    if isinstance(tr, str) and tr.strip():
        return tr.strip()
    if isinstance(tr, dict):
        if target_lang and str(tr.get(target_lang) or '').strip():
            return str(tr[target_lang]).strip()
        for v in tr.values():
            if str(v or '').strip():
                return str(v).strip()
    if str(cue.get('translated') or '').strip():
        return str(cue['translated']).strip()
    return str(cue.get('text') or '').strip()


def _cue_source_text(cue: dict) -> str:
    return str(cue.get('src') if cue.get('src') is not None else cue.get('text') or '').strip()


def format_srt(cues: list, mode: str = 'target', target_lang: str = None, bilingual_order: str = 'target_top') -> str:
    mode = str(mode or 'target').strip().lower()
    out = []
    idx = 0
    for c in (cues or []):
        src = _cue_source_text(c)
        tgt = _cue_target_text(c, target_lang)
        if mode == 'source':
            txt = src
        elif mode == 'bilingual':
            if tgt and src and tgt != src:
                txt = f'{src}\n{tgt}' if bilingual_order == 'source_top' else f'{tgt}\n{src}'
            else:
                txt = tgt or src
        else:
            txt = tgt or src
        if not txt:
            continue
        idx += 1
        out.append(f'{idx}\n{_srt_time(c.get("start", 0))} --> {_srt_time(c.get("end", 0))}\n{txt}')
    return '\n\n'.join(out) + ('\n' if out else '')


def _build_burn_cues(cues: list, target_lang: str = None, bilingual: bool = False,
                     bilingual_order: str = 'target_top') -> list:
    burn = []
    for c in (cues or []):
        src = _cue_source_text(c)
        tgt = _cue_target_text(c, target_lang)
        if bilingual and tgt and src and tgt != src:
            text = f'{src}\n{tgt}' if bilingual_order == 'source_top' else f'{tgt}\n{src}'
        else:
            text = tgt or src
        if not text:
            continue
        burn.append({
            'start': float(c.get('start') or 0.0),
            'end': float(c.get('end') or 0.0),
            'text': text,
        })
    return burn


class EraseSubClient:
    """Thin HTTP client matching EraseSub center-global API."""

    def __init__(self, base_url: str, api_key: str, lang: str = 'en', *, protect_files=False):
        self.protect_files = protect_files
        self.base_url = (base_url or '').rstrip('/')
        self.api_key = (api_key or '').strip()
        self.lang = (lang or 'en').strip() or 'en'
        if not self.base_url:
            raise ValueError('ERASESUB_BASE_URL cannot be empty')
        if not self.api_key:
            raise ValueError(
                'ERASESUB_API_KEY is missing. Generate an API key (esk_...) at '
                f'{self.base_url}/api-console and set ERASESUB_API_KEY.'
            )

    def _headers(self, extra=None):
        headers = {
            'Authorization': f'Bearer {self.api_key}',
            'X-Lang': self.lang,
            'User-Agent': f'EraseSub-MCP/{SERVER_INFO["version"]}',
        }
        if extra:
            headers.update(extra)
        return headers

    def _parse_error(self, exc: urllib.error.HTTPError) -> ApiError:
        raw = exc.read().decode('utf-8', errors='replace')
        msg = raw
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                msg = parsed.get('error') or parsed.get('detail') or parsed.get('message') or raw
        except ValueError:
            pass
        return ApiError(exc.code, str(msg))

    def request_json(self, method: str, path: str, body=None, timeout: int = 60):
        url = self.base_url + path
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode('utf-8')
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise self._parse_error(exc) from exc

    def _put_raw(self, url: str, data: bytes, auth: bool = False, timeout: int = 300):
        # IMPORTANT: Cloudflare R2 / S3 presigned part URLs sign Content-Type: application/octet-stream.
        # Omitting this header causes HTTP 403 SignatureDoesNotMatch on R2!
        headers = self._headers({'Content-Type': PART_CONTENT_TYPE}) if auth else {
            'Content-Type': PART_CONTENT_TYPE
        }
        req = urllib.request.Request(url, data=data, headers=headers, method='PUT')
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
                return json.loads(raw) if raw.strip().startswith('{') else {}
        except urllib.error.HTTPError as exc:
            raise self._parse_error(exc) from exc

    def _download_url(self, url: str, dest: Path, timeout: int = 300) -> Path:
        req = urllib.request.Request(url, headers=self._headers(), method='GET')
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.protect_files and (dest.suffix.lower() != '.mp4' or dest.exists()):
            raise ValueError('Please specify a new .mp4 path; existing files will not be overwritten.')
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.part', delete=False) as part:
            tmp = Path(part.name)
        try:
            with _OPENER.open(req, timeout=timeout) as resp, open(tmp, 'wb') as out:
                while True:
                    block = resp.read(1024 * 1024)
                    if not block:
                        break
                    out.write(block)
            if self.protect_files:
                if os.name == 'nt':
                    tmp.rename(dest)
                else:
                    os.link(tmp, dest)
                    tmp.unlink()
            else:
                os.replace(tmp, dest)
            return dest
        except BaseException:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise

    def get_me(self):
        return self.request_json('GET', '/api/user/me')

    def get_task(self, task_id: str):
        return self.request_json('GET', f'/api/user/tasks/{urllib.parse.quote(task_id)}')

    def redo_task(self, task_id: str, mode: str = 'region', region=None, erase_scope: str = None):
        payload = {'mode': mode}
        if mode == 'region':
            payload['region'] = _format_region(region)
        elif erase_scope == 'all':
            payload['erase_scope'] = 'all'
        return self.request_json('POST', f'/api/user/tasks/{urllib.parse.quote(task_id)}/redo', payload)

    def submit_url(self, url: str, mode: str = 'auto', region=None, name: str = None,
                   erase_scope: str = None, idempotency_key: str = None,
                   studio_project: bool = False, project_id: str = None):
        payload = {'url': url, 'mode': mode}
        if mode == 'region':
            payload['region'] = _format_region(region)
        elif erase_scope == 'all':
            payload['erase_scope'] = 'all'
        if name:
            payload['name'] = name
        if idempotency_key:
            payload['idempotency_key'] = idempotency_key
        if studio_project or project_id:
            payload['studio_project'] = True
        if project_id:
            payload['project_id'] = str(project_id)[:64]
        return self.request_json('POST', '/api/user/tasks/from-url', payload, timeout=180)

    def upload_file(self, file_path: Path, mode: str = 'auto', region=None, erase_scope: str = None,
                    studio_project: bool = False, project_id: str = None):
        path = Path(file_path)
        if not path.is_file():
            raise ValueError(f'Local video file not found: {path}')
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise ValueError(f'Only mp4/mov/m4v videos are supported: {path.name}')
        size = path.stat().st_size
        init_body = {'name': path.name, 'size': size}
        if studio_project or project_id:
            init_body['studio_project'] = True
        if project_id:
            init_body['project_id'] = str(project_id)[:64]
        start = self.request_json('POST', '/api/user/uploads', init_body)
        upload_id = start['id']
        try:
            if start.get('storage') == 's3':
                part_size = int(start['part_size'])
                total_parts = int(start['parts'])
                done = set(start.get('done') or [])
                pending = [n for n in range(1, total_parts + 1) if n not in done]
                with open(path, 'rb') as f:
                    for idx in range(0, len(pending), 20):
                        batch = pending[idx:idx + 20]
                        links = self.request_json(
                            'POST', f'/api/user/uploads/{upload_id}/parts', {'parts': batch}
                        )['urls']
                        for part_no in batch:
                            f.seek((part_no - 1) * part_size)
                            chunk = f.read(part_size)
                            self._put_raw(links[str(part_no)], chunk, auth=False, timeout=300)
            else:
                chunk_size = int(start.get('chunk') or (8 * 1024 * 1024))
                offset = int(start.get('have') or 0)
                with open(path, 'rb') as f:
                    f.seek(offset)
                    while offset < size:
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        url = f'{self.base_url}/api/user/uploads/{upload_id}?offset={offset}'
                        self._put_raw(url, chunk, auth=True, timeout=300)
                        offset += len(chunk)

            finish_body = {'mode': mode}
            if mode == 'region':
                finish_body['region'] = _format_region(region)
            elif erase_scope == 'all':
                finish_body['erase_scope'] = 'all'
            if studio_project or project_id:
                finish_body['studio_project'] = True
            if project_id:
                finish_body['project_id'] = str(project_id)[:64]
            return self.request_json('POST', f'/api/user/uploads/{upload_id}/finish', finish_body, timeout=180)
        except BaseException:
            try:
                self.request_json('DELETE', f'/api/user/uploads/{upload_id}')
            except Exception:
                pass
            raise

    def wait_task(self, task_id: str, timeout: int = 1800, poll_interval: float = 3.0):
        deadline = time.time() + max(10, timeout)
        interval = max(1.5, float(poll_interval))
        while True:
            task = self.get_task(task_id)
            if task.get('status') in ('done', 'failed', 'cancelled'):
                return task
            if time.time() >= deadline:
                return task
            time.sleep(interval)
            interval = min(8.0, interval * 1.15)

    def download_output(self, task_id: str, dest: Path):
        url = f'{self.base_url}/api/user/tasks/{urllib.parse.quote(task_id)}/output?download=1'
        return self._download_url(url, dest, timeout=300)

    # -- Subtitle Translation & Drama Studio API
    def get_studio_config(self):
        return self.request_json('GET', '/api/studio/config')

    def list_studio_projects(self):
        return self.request_json('GET', '/api/studio/projects')

    def save_studio_project(self, project: dict):
        return self.request_json('POST', '/api/studio/projects', project)

    def delete_studio_project(self, project_id: str):
        return self.request_json('DELETE', f'/api/studio/projects/{urllib.parse.quote(project_id)}')

    def get_task_ocr(self, task_id: str):
        return self.request_json('GET', f'/api/studio/tasks/{urllib.parse.quote(task_id)}/ocr')

    def transcribe_asr(self, task_id: str, language_hint: str = None, custom_vocabulary: list = None):
        payload = {'taskId': task_id}
        if language_hint:
            payload['languageHint'] = str(language_hint)
        if custom_vocabulary:
            payload['customVocabulary'] = list(custom_vocabulary)
        return self.request_json('POST', '/api/studio/asr/transcribe', payload, timeout=240)

    def fuse_subtitles(self, ocr_cues: list = None, asr_cues: list = None, task_id: str = None,
                       row_key: str = '0', mode: str = 'auto_fuse'):
        payload = {'mode': mode, 'rowKey': str(row_key)}
        if task_id:
            payload['taskId'] = task_id
        if ocr_cues is not None:
            payload['ocrCues'] = ocr_cues
        if asr_cues is not None:
            payload['asrCues'] = asr_cues
        return self.request_json('POST', '/api/studio/extract/fuse', payload, timeout=90)

    def translate_cues(self, cues: list, target_lang: str, source_lang: str = 'zh-Hans',
                       glossary: list = None, duration_seconds: float = 0.0,
                       extra_language: bool = False, srt_only: bool = False,
                       cps_limit: int = 22, custom_prompt: str = None, task_id: str = None):
        payload = {
            'cues': cues,
            'targetLang': target_lang,
            'targetLangName': _lang_display(target_lang),
            'sourceLang': source_lang,
            'sourceLangName': _lang_display(source_lang),
            'glossary': glossary or [],
            'extraLanguage': bool(extra_language),
            'srtOnly': bool(srt_only),
            'cpsLimit': int(cps_limit or 22),
        }
        if duration_seconds and duration_seconds > 0:
            payload['durationSeconds'] = float(duration_seconds)
        if custom_prompt:
            payload['customPrompt'] = str(custom_prompt)
        if task_id:
            payload['taskId'] = task_id
        return self.request_json('POST', '/api/studio/translate', payload, timeout=240)

    def condense_cues(self, cues: list, target_lang: str, cps_limit: int = 20, glossary: list = None):
        payload = {
            'cues': cues,
            'targetLangName': _lang_display(target_lang),
            'cpsLimit': int(cps_limit or 20),
            'glossary': glossary or [],
        }
        return self.request_json('POST', '/api/studio/condense-all', payload, timeout=180)

    def extract_glossary(self, cues: list, target_lang: str = 'en-US', existing_glossary: list = None, ep_num: int = 1):
        payload = {
            'cues': cues,
            'targetLangName': _lang_display(target_lang),
            'existingGlossary': existing_glossary or [],
            'epNum': int(ep_num or 1),
        }
        return self.request_json('POST', '/api/studio/glossary/extract', payload, timeout=120)

    def scan_incremental_glossary(self, episodes: list, target_lang: str = 'en-US',
                                  existing_glossary: list = None, window_episodes: int = 5):
        payload = {
            'episodes': episodes,
            'targetLangName': _lang_display(target_lang),
            'existingGlossary': existing_glossary or [],
            'windowEpisodes': int(window_episodes or 5),
        }
        return self.request_json('POST', '/api/studio/glossary/scan-incremental', payload, timeout=240)

    def burn_subtitles(self, task_id: str, cues: list, use_clean_master: bool = True,
                       preset: str = None, style: dict = None):
        payload = {
            'taskId': task_id,
            'cues': cues,
            'useCleanMaster': bool(use_clean_master),
        }
        if preset:
            payload['preset'] = str(preset)
        if isinstance(style, dict) and style:
            payload['style'] = style
        return self.request_json('POST', '/api/studio/burn', payload, timeout=600)

    def download_burn(self, burn_id: str, dest: Path):
        url = f'{self.base_url}/api/studio/burns/{urllib.parse.quote(burn_id)}/download'
        return self._download_url(url, dest, timeout=300)

    # -- Built-in AI-to-Human Support escalation
    def create_support_thread(self, subject: str, message: str, task_id: str = None, contact: str = None):
        payload = {
            'subject': str(subject or 'MCP Support Request')[:120],
            'message': str(message or '')[:4000],
            'source': 'mcp',
        }
        if task_id:
            payload['task_id'] = str(task_id)[:64]
        if contact:
            payload['contact'] = str(contact)[:120]
        return self.request_json('POST', '/api/site/support/threads', payload)

    def reply_support_thread(self, thread_id: int, message: str):
        return self.request_json(
            'POST',
            f'/api/site/support/threads/{int(thread_id)}/reply',
            {'message': str(message or '')[:4000]},
        )

    def list_support_threads(self):
        return self.request_json('GET', '/api/site/support/threads')

    def get_support_thread(self, thread_id: int):
        return self.request_json('GET', f'/api/site/support/threads/{int(thread_id)}')


def _format_region(region) -> str:
    """Convert [x1,y1,x2,y2], [[x1,y1,x2,y2], ...], or 'x1,y1,x2,y2[@s-e];...' into backend format (max 5 boxes)."""
    if region is None:
        raise ValueError('region is required when mode="region"')
    if isinstance(region, str):
        text = region.strip()
        if not text:
            raise ValueError('region cannot be empty')
        return text
    if isinstance(region, (list, tuple)) and region:
        if isinstance(region[0], (int, float)):
            boxes = [region]
        else:
            boxes = list(region)
        parts = []
        for box in boxes[:MAX_REGION_BOXES]:
            if not isinstance(box, (list, tuple)) or len(box) not in (4, 6):
                raise ValueError('Each box must be [x1, y1, x2, y2] or [x1, y1, x2, y2, start_sec, end_sec]')
            x1, y1, x2, y2 = [max(0.0, min(1.0, float(v))) for v in box[:4]]
            x1, x2 = min(x1, x2), max(x1, x2)
            y1, y2 = min(y1, y2), max(y1, y2)
            item = f'{x1:.4f},{y1:.4f},{x2:.4f},{y2:.4f}'
            if len(box) == 6:
                s_val = max(0.0, float(box[4]))
                e_val = float(box[5]) if box[5] is not None else None
                item += f'@{s_val:.1f}-{"" if e_val is None else f"{e_val:.1f}"}'
            parts.append(item)
        if not parts:
            raise ValueError('region cannot be empty')
        return ';'.join(parts)
    raise ValueError('region must be [x1,y1,x2,y2], [[x1,y1,x2,y2], ...], or a formatted string')


def _extract_preview_frames(file_path: Path, count: int = 4):
    path = Path(file_path)
    if not path.is_file():
        raise ValueError(f'Local video file not found: {path}')
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise RuntimeError('ffmpeg not found on PATH; pass normalized region coordinates directly or use mode="auto"')
    count = max(1, min(8, int(count or 4)))
    out_dir = Path(tempfile.mkdtemp(prefix='erasesub-preview-'))
    ffprobe = shutil.which('ffprobe')
    duration = None
    width = height = None
    if ffprobe:
        probe = subprocess.run(
            [ffprobe, '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height:format=duration', '-of', 'json', str(path)],
            capture_output=True, text=True, timeout=15,
        )
        if probe.returncode == 0:
            try:
                meta = json.loads(probe.stdout)
                duration = float((meta.get('format') or {}).get('duration') or 0) or None
                st = (meta.get('streams') or [{}])[0]
                width, height = st.get('width'), st.get('height')
            except (ValueError, IndexError, TypeError):
                pass
    frames = []
    for idx in range(count):
        out_img = out_dir / f'frame_{idx + 1}.jpg'
        ts = (duration * (idx + 0.5) / count) if duration else (idx * 2.0)
        cmd = [ffmpeg, '-y', '-ss', f'{ts:.2f}', '-i', str(path), '-frames:v', '1',
               '-vf', 'scale=min(960\\,iw):-2', '-q:v', '3', str(out_img)]
        subprocess.run(cmd, capture_output=True, timeout=20)
        if out_img.is_file():
            frames.append({'index': idx + 1, 'timestamp': round(ts, 2), 'path': str(out_img)})
    if not frames:
        raise RuntimeError('Failed to extract preview frames; verify the video file is readable')
    return {'file': str(path), 'width': width, 'height': height, 'duration': duration, 'frames': frames}


def _default_output_path(src: Path, output_path: str = None, suffix: str = '-clean') -> Path:
    if output_path:
        p = Path(output_path)
        if p.is_dir() or str(output_path).endswith(('/', '\\')):
            return p / f'{src.stem}{suffix}.mp4'
        return p
    return src.with_name(f'{src.stem}{suffix}.mp4')


def _scan_folder(folder: Path, recursive: bool = False):
    if not folder.is_dir():
        raise ValueError(f'Local folder not found: {folder}')
    it = folder.rglob('*') if recursive else folder.iterdir()
    files = []
    for p in sorted(it):
        if not p.is_file():
            continue
        if p.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        if p.stem.endswith('-clean'):
            continue
        if 'erasesub-output' in p.parts:
            continue
        files.append(p)
    return files


def _load_project_glossary(client: EraseSubClient, project_id: str) -> list:
    if not project_id:
        return []
    res = client.list_studio_projects()
    for proj in (res.get('projects') or []):
        if str(proj.get('id') or '') == str(project_id):
            return list(proj.get('glossary') or [])
    return []


TOOLS = [
    {
        'name': 'get_account_info',
        'description': (
            'Check your EraseSub account status, isolated Business API balance (minutes & seconds), '
            'translation multipliers, and task counts before submitting videos or translation jobs.'
        ),
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'preview_video_frames',
        'description': (
            'Extract evenly spaced preview frames from a local video so the AI can visually inspect where '
            'hardcoded subtitles or editing text overlays appear and estimate normalized [x1,y1,x2,y2] '
            'coordinates (0.0-1.0) for remove_subtitles(mode="region").'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'file_path': {'type': 'string', 'description': 'Absolute path to local video file'},
                'count': {'type': 'integer', 'default': 4, 'minimum': 1, 'maximum': 8},
            },
            'required': ['file_path'],
        },
    },
    {
        'name': 'remove_subtitles',
        'description': (
            'Remove hardcoded (burned-in) subtitles from a single video you own or are licensed to edit '
            '(1.0x API minutes). Accepts a local file_path OR public video_url. mode="auto" finds subtitles '
            'automatically (set erase_scope="all" to also erase editing titles, stickers, and corner badges '
            'while keeping product/scene text). mode="region" erases up to 5 normalized boxes [x1,y1,x2,y2] '
            '(optional timestamps [x1,y1,x2,y2,start,end]). Set studio_project=true to keep clean master for 48h.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'file_path': {'type': 'string', 'description': 'Local video path (.mp4/.mov/.m4v)'},
                'video_url': {'type': 'string', 'description': 'Public http/https video URL'},
                'mode': {'type': 'string', 'enum': ['auto', 'region'], 'default': 'auto'},
                'erase_scope': {
                    'type': 'string',
                    'enum': ['subtitles', 'all'],
                    'default': 'subtitles',
                    'description': 'For mode="auto": "subtitles" (default) or "all" (Subtitles + Text Overlays)',
                },
                'region': {
                    'description': 'Normalized box(es) 0-1 for mode="region": [x1,y1,x2,y2] or up to 5 boxes [[...], ...]',
                },
                'studio_project': {'type': 'boolean', 'default': False, 'description': 'Keep task master for 48h for translation/burn-in reuse'},
                'project_id': {'type': 'string', 'description': 'Optional cloud Studio project ID'},
                'output_path': {'type': 'string', 'description': 'Optional local output file path or directory'},
                'wait': {'type': 'boolean', 'default': True, 'description': 'Wait until finished and download automatically'},
                'timeout_seconds': {'type': 'integer', 'default': 1800},
            },
        },
    },
    {
        'name': 'batch_remove_subtitles',
        'description': (
            'Batch-remove hardcoded subtitles from all videos in a local folder (automatically skips '
            'already cleaned outputs). Supports auto mode (subtitles or subtitles+overlays) or region mode, '
            'and downloads finished videos to output_dir (default: <folder_path>/erasesub-output).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'folder_path': {'type': 'string', 'description': 'Local folder containing videos'},
                'output_dir': {'type': 'string', 'description': 'Optional output folder path'},
                'recursive': {'type': 'boolean', 'default': False},
                'mode': {'type': 'string', 'enum': ['auto', 'region'], 'default': 'auto'},
                'erase_scope': {'type': 'string', 'enum': ['subtitles', 'all'], 'default': 'subtitles'},
                'region': {'description': 'Normalized box(es) for mode="region" (up to 5 boxes)'},
                'studio_project': {'type': 'boolean', 'default': False},
                'project_id': {'type': 'string'},
                'wait': {'type': 'boolean', 'default': True},
                'concurrency': {'type': 'integer', 'default': 2, 'minimum': 1, 'maximum': 4},
                'timeout_seconds': {'type': 'integer', 'default': 3600},
            },
            'required': ['folder_path'],
        },
    },
    {
        'name': 'get_task_status',
        'description': 'Check real-time task status, queue position, detected subtitle bands, and free_redo_left.',
        'inputSchema': {
            'type': 'object',
            'properties': {'task_id': {'type': 'string'}},
            'required': ['task_id'],
        },
    },
    {
        'name': 'redo_task',
        'description': (
            'Reprocess a completed or failed video (first redo per video is free). Useful when minor '
            'subtitle residue remains or you want to adjust boxed regions or switch erase_scope.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string'},
                'mode': {'type': 'string', 'enum': ['region', 'auto'], 'default': 'region'},
                'erase_scope': {'type': 'string', 'enum': ['subtitles', 'all'], 'default': 'subtitles'},
                'region': {'description': 'Normalized box(es) for mode="region" (up to 5 boxes)'},
                'wait': {'type': 'boolean', 'default': True},
                'output_path': {'type': 'string', 'description': 'Optional local path to save the redone video'},
            },
            'required': ['task_id'],
        },
    },
    {
        'name': 'download_task_output',
        'description': 'Download a completed task video to a local file path or folder.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string'},
                'output_path': {'type': 'string', 'description': 'Local file path or directory'},
            },
            'required': ['task_id', 'output_path'],
        },
    },
    {
        'name': 'extract_subtitles',
        'description': (
            'Extract timestamped source subtitles from a completed EraseSub task. '
            'source="ocr" (0x free) reads exact on-screen text detected during subtitle removal; '
            'source="asr" (0.5x API minutes) runs Voice ASR with speaker diarization for clean/dubbed videos; '
            'source="auto_fuse" (default) uses OCR primary and optionally fuses ASR (if use_asr=true or OCR is empty) '
            'to filter non-dialogue noise, add speaker tags, restore punctuation, and fill gaps.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string', 'description': 'EraseSub task ID'},
                'source': {'type': 'string', 'enum': ['auto_fuse', 'ocr', 'asr'], 'default': 'auto_fuse'},
                'row_key': {'type': 'string', 'default': '0', 'description': 'OCR row index when original video has bilingual rows'},
                'use_asr': {'type': 'boolean', 'default': False, 'description': 'Force Voice ASR (0.5x) alongside OCR in auto_fuse mode'},
                'language_hint': {'type': 'string', 'description': 'Optional spoken language hint for ASR (e.g. zh, en, es)'},
                'custom_vocabulary': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Optional proper nouns to boost ASR accuracy'},
                'save_srt_path': {'type': 'string', 'description': 'Optional local path to save extracted source .srt'},
            },
            'required': ['task_id'],
        },
    },
    {
        'name': 'manage_glossary',
        'description': (
            'Manage cross-episode series glossaries and cloud Studio projects (0x free, synced with erasesub.com/drama-studio). '
            'Actions: "list_projects", "get_project", "save_project", "extract" (AI proper-noun extraction for 1 episode), '
            '"scan_incremental" (rolling multi-episode discovery across Ep 1..N that preserves locked terms and merges ASR aliases).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'action': {
                    'type': 'string',
                    'enum': ['list_projects', 'get_project', 'save_project', 'extract', 'scan_incremental'],
                },
                'project_id': {'type': 'string', 'description': 'Cloud project ID (for get_project / save_project)'},
                'title': {'type': 'string', 'description': 'Project title (for save_project)'},
                'source_lang': {'type': 'string', 'default': 'zh-Hans'},
                'target_lang': {'type': 'string', 'default': 'en-US'},
                'glossary': {
                    'type': 'array',
                    'description': 'Glossary entries: [{"source": "...", "target": "...", "aliases": [], "note": "", "forbidden": ""}]',
                },
                'cues': {'type': 'array', 'description': 'Episode cues for action="extract"'},
                'episodes': {
                    'type': 'array',
                    'description': 'Multi-episode payload for action="scan_incremental": [{"epId": "ep1", "epNum": 1, "cues": [...]}]',
                },
                'ep_num': {'type': 'integer', 'default': 1},
                'window_episodes': {'type': 'integer', 'default': 5, 'minimum': 1, 'maximum': 10},
                'project_data': {'type': 'object', 'description': 'Optional extra project fields for save_project'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'translate_subtitles',
        'description': (
            'Context-aware subtitle translation into 32+ languages with glossary locking (billed from isolated API pool: '
            '0.5x API minutes on Pro/Business API, 1.0x on Basic first language; 0.5x for extra_language or srt_only; '
            'auto-refund on error). Accepts inline cues OR local srt_path, optionally loads locked glossary from project_id, '
            'runs 0x AI condense (condense=true), and writes target/bilingual .srt to output_srt_path.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'cues': {'type': 'array', 'description': 'Subtitle cues [{"id":1,"start":0,"end":3,"src":"..."}]'},
                'srt_path': {'type': 'string', 'description': 'Alternative to cues: load cues from a local .srt file'},
                'target_lang': {'type': 'string', 'description': 'Target language code (e.g. en-US, es-419, pt-BR, ar, ja, ko, fr, id, th)'},
                'source_lang': {'type': 'string', 'default': 'zh-Hans'},
                'task_id': {'type': 'string', 'description': 'Optional associated EraseSub task_id'},
                'project_id': {'type': 'string', 'description': 'Optional cloud project_id to auto-load locked glossary'},
                'glossary': {'type': 'array', 'description': 'Optional inline glossary overrides/additions'},
                'duration_seconds': {'type': 'number', 'description': 'Optional video duration in seconds'},
                'extra_language': {'type': 'boolean', 'default': False, 'description': 'Set true when translating an additional target language on the same video (0.5x)'},
                'srt_only': {'type': 'boolean', 'default': False, 'description': 'Set true for SRT-only translation without video erasure (0.5x)'},
                'cps_limit': {'type': 'integer', 'default': 22, 'minimum': 12, 'maximum': 35},
                'custom_prompt': {'type': 'string', 'description': 'Optional tone/style instructions (max 600 chars)'},
                'condense': {'type': 'boolean', 'default': False, 'description': 'Run 0x AI Condense All pass after translation for tighter reading speed'},
                'output_srt_path': {'type': 'string', 'description': 'Optional local path to save translated .srt'},
                'srt_format': {'type': 'string', 'enum': ['target', 'bilingual', 'source'], 'default': 'target'},
                'bilingual_order': {'type': 'string', 'enum': ['target_top', 'source_top'], 'default': 'target_top'},
            },
            'required': ['target_lang'],
        },
    },
    {
        'name': 'burn_subtitles',
        'description': (
            'Burn styled single-language or bilingual subtitles onto a completed EraseSub task video via cloud FFmpeg '
            '(0x free) and download the finished MP4. Supports built-in presets (viral-yellow, clean-white, cinema-box, '
            'rtl-arabic) or custom style overrides (fontSize, color, strokeColor, bgEnabled, yPercent, marginX).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string', 'description': 'Completed EraseSub task ID'},
                'cues': {'type': 'array', 'description': 'Cues with start/end and text (or tr/src)'},
                'srt_path': {'type': 'string', 'description': 'Alternative to cues: burn a local .srt file'},
                'target_lang': {'type': 'string', 'description': 'Language key when cues contain tr maps'},
                'bilingual': {'type': 'boolean', 'default': False},
                'bilingual_order': {'type': 'string', 'enum': ['target_top', 'source_top'], 'default': 'target_top'},
                'use_clean_master': {'type': 'boolean', 'default': True, 'description': 'Burn onto cleaned video (true) or original video (false)'},
                'preset': {'type': 'string', 'enum': BURN_PRESETS, 'default': 'viral-yellow'},
                'style': {'type': 'object', 'description': 'Optional custom style overrides'},
                'output_path': {'type': 'string', 'description': 'Local .mp4 path or directory to save the subtitled video'},
            },
            'required': ['task_id'],
        },
    },
    {
        'name': 'export_srt',
        'description': (
            'Local stdlib helper (0x free): write cues to a UTF-8 .srt file (target, source, or bilingual) '
            'OR parse an existing local .srt file into structured cues JSON.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'action': {'type': 'string', 'enum': ['write', 'read'], 'default': 'write'},
                'srt_path': {'type': 'string', 'description': 'Local .srt path to write or read'},
                'cues': {'type': 'array', 'description': 'Cues list (required when action="write")'},
                'mode': {'type': 'string', 'enum': ['target', 'bilingual', 'source'], 'default': 'target'},
                'target_lang': {'type': 'string'},
                'bilingual_order': {'type': 'string', 'enum': ['target_top', 'source_top'], 'default': 'target_top'},
            },
            'required': ['srt_path'],
        },
    },
    {
        'name': 'translate_video',
        'description': (
            'One-stop drama/video localization pipeline: (1) upload local video or URL and remove hardcoded subtitles '
            '(1.0x API min, skipped if task_id is provided or erase_hardsubs=false), (2) extract subtitles via OCR / ASR / '
            'auto_fuse, (3) translate into target_lang with glossary locking (0.5x API min on Pro/Business API -> 1.5x total; '
            '1.0x on Basic -> 2.0x total), (4) burn styled single/bilingual subtitles onto clean master and download MP4 (0x free), '
            'and (5) export UTF-8 .srt locally.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'file_path': {'type': 'string', 'description': 'Local video path (.mp4/.mov/.m4v)'},
                'video_url': {'type': 'string', 'description': 'Public http/https video URL'},
                'task_id': {'type': 'string', 'description': 'Reuse an existing completed EraseSub task_id (skips re-erasing)'},
                'target_lang': {'type': 'string', 'description': 'Target language code (e.g. en-US, es-419, pt-BR, ar, ja, ko)'},
                'source_lang': {'type': 'string', 'default': 'zh-Hans'},
                'erase_hardsubs': {'type': 'boolean', 'default': True, 'description': 'Erase original hardcoded subtitles before burning new subtitles'},
                'erase_scope': {'type': 'string', 'enum': ['subtitles', 'all'], 'default': 'subtitles'},
                'use_asr': {'type': 'boolean', 'default': False, 'description': 'Use Voice ASR (0.5x) for clean videos or OCR+ASR fusion'},
                'project_id': {'type': 'string', 'description': 'Optional cloud project ID to load locked cross-episode glossary'},
                'glossary': {'type': 'array', 'description': 'Optional glossary entries [{"source":"...","target":"..."}]'},
                'bilingual': {'type': 'boolean', 'default': False},
                'bilingual_order': {'type': 'string', 'enum': ['target_top', 'source_top'], 'default': 'target_top'},
                'style_preset': {'type': 'string', 'enum': BURN_PRESETS, 'default': 'viral-yellow'},
                'style': {'type': 'object', 'description': 'Optional style overrides for burn-in'},
                'burn_mp4': {'type': 'boolean', 'default': True, 'description': 'Burn translated subtitles into MP4 (0x free)'},
                'condense': {'type': 'boolean', 'default': False, 'description': 'Run 0x AI Condense All pass before burning'},
                'cps_limit': {'type': 'integer', 'default': 22},
                'custom_prompt': {'type': 'string'},
                'output_mp4_path': {'type': 'string', 'description': 'Optional output MP4 path or folder'},
                'output_srt_path': {'type': 'string', 'description': 'Optional output SRT path'},
                'timeout_seconds': {'type': 'integer', 'default': 1800},
            },
            'required': ['target_lang'],
        },
    },
    {
        'name': 'contact_support',
        'description': (
            'Send a message directly to EraseSub human support (reaches the live support inbox, email, '
            'and instant team alerts). Call this when a task fails unexpectedly, subtitle residue remains '
            'after a redo, billing/quota questions arise, or the user wants to report an issue. Pass '
            'thread_id to follow up on an existing support conversation.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'subject': {'type': 'string', 'description': 'Short summary of the issue (required for new thread)'},
                'message': {'type': 'string', 'description': 'Detailed description including error messages or symptoms'},
                'task_id': {'type': 'string', 'description': 'Optional EraseSub task_id related to this issue'},
                'thread_id': {'type': 'integer', 'description': 'Optional existing support thread ID to reply to'},
                'contact': {'type': 'string', 'description': 'Optional contact email if different from account email'},
            },
            'required': ['message'],
        },
    },
    {
        'name': 'get_support_messages',
        'description': (
            'List your support conversations with EraseSub human support, or pass thread_id to read '
            'full replies from the support team.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'thread_id': {'type': 'integer', 'description': 'Optional thread ID to fetch full message history'},
            },
        },
    },
]


def _extract_subtitles_impl(client: EraseSubClient, args: dict) -> dict:
    task_id = str(args['task_id']).strip()
    source = str(args.get('source') or 'auto_fuse').strip().lower()
    row_key = str(args.get('row_key') if args.get('row_key') is not None else '0')
    use_asr = bool(args.get('use_asr', False))

    ocr_cues = []
    ocr_rows = []
    asr_cues = []
    asr_charged = 0.0
    speakers = []

    if source in ('ocr', 'auto_fuse'):
        ocr = client.get_task_ocr(task_id)
        ocr_rows = ocr.get('rows') or []
        by_row = ocr.get('cuesByRow') or {}
        ocr_cues = by_row.get(row_key) or by_row.get(str(ocr.get('dominantRow', 0))) or []

    need_asr = source == 'asr' or (source == 'auto_fuse' and (use_asr or not ocr_cues))
    if need_asr:
        asr = client.transcribe_asr(
            task_id,
            language_hint=args.get('language_hint'),
            custom_vocabulary=args.get('custom_vocabulary'),
        )
        asr_cues = asr.get('cues') or []
        asr_charged = float(asr.get('chargedSeconds') or 0.0)
        speakers = asr.get('speakers') or []

    if source == 'ocr':
        cues = ocr_cues
        stats = {'mode': 'ocr_only', 'ocrInput': len(ocr_cues), 'fusedCount': len(ocr_cues)}
    elif source == 'asr':
        cues = asr_cues
        stats = {'mode': 'asr_only', 'asrInput': len(asr_cues), 'fusedCount': len(asr_cues)}
    else:
        if ocr_cues or asr_cues:
            fused = client.fuse_subtitles(
                ocr_cues=ocr_cues, asr_cues=asr_cues, task_id=task_id, row_key=row_key, mode='auto_fuse',
            )
            cues = fused.get('cues') or []
            stats = fused.get('stats') or {}
        else:
            cues, stats = [], {'mode': 'empty', 'fusedCount': 0}

    out = {
        'ok': True,
        'task_id': task_id,
        'source': source,
        'cue_count': len(cues),
        'ocr_rows': ocr_rows,
        'speakers': speakers,
        'asr_charged_seconds': asr_charged,
        'stats': stats,
        'cues': cues,
    }
    if args.get('save_srt_path') and cues:
        srt_path = Path(args['save_srt_path'])
        srt_path.parent.mkdir(parents=True, exist_ok=True)
        srt_path.write_text(format_srt(cues, mode='source'), encoding='utf-8')
        out['saved_srt_path'] = str(srt_path)
    return out


def handle_tool(client: EraseSubClient, name: str, args: dict):
    args = args or {}
    if name == 'preview_video_frames':
        return _extract_preview_frames(Path(args['file_path']), count=int(args.get('count') or 4))

    if name == 'get_account_info':
        me = client.get_me()
        api_sec = float(me.get('api_credits_seconds') or 0)
        api_min = me.get('api_credits_minutes')
        if api_min is None:
            api_min = round(api_sec / 60.0, 2)
        studio_cfg = {}
        try:
            studio_cfg = client.get_studio_config()
        except Exception:
            pass
        return {
            'username': (me.get('user') or {}).get('username'),
            'api_enabled': bool((me.get('user') or {}).get('api_enabled', True)),
            'api_credits_minutes': api_min,
            'api_credits_seconds': int(api_sec),
            **({'billing': 'enterprise', 'limits': me.get('limits')} if me.get('billing') == 'enterprise' else {}),
            'web_credits_minutes': me.get('credits_minutes', 0),
            'plan': me.get('plan'),
            'task_counts': me.get('counts', {}),
            'studio': {
                'enabled': bool(studio_cfg.get('enabled', True)),
                'translate_multiplier': studio_cfg.get('translateMultiplier', 0.5),
                'one_stop_multiplier': studio_cfg.get('multiplier', 1.5),
                'extra_lang_multiplier': studio_cfg.get('extraLangMultiplier', 0.5),
                'asr_multiplier': studio_cfg.get('asrMultiplier', 0.5),
                'burn_presets': studio_cfg.get('burnPresets', BURN_PRESETS),
            },
            'supported_features': [
                'hardcoded_subtitle_removal', 'text_overlay_removal', 'region_removal',
                'subtitle_translation', 'ocr_asr_extraction', 'cross_episode_glossary',
                'subtitle_burn_in', 'srt_export', 'human_support',
            ],
        }

    if name == 'remove_subtitles':
        file_path = args.get('file_path')
        video_url = args.get('video_url')
        if bool(file_path) == bool(video_url):
            raise ValueError('Provide exactly one of file_path or video_url')
        mode = args.get('mode') or 'auto'
        erase_scope = args.get('erase_scope') or 'subtitles'
        region = args.get('region')
        studio_project = bool(args.get('studio_project', False))
        project_id = args.get('project_id')
        if file_path:
            src = Path(file_path)
            task = client.upload_file(
                src, mode=mode, region=region, erase_scope=erase_scope,
                studio_project=studio_project, project_id=project_id,
            )
        else:
            src = None
            task = client.submit_url(
                video_url, mode=mode, region=region, erase_scope=erase_scope,
                idempotency_key=args.get('idempotency_key'),
                studio_project=studio_project, project_id=project_id,
            )

        if not args.get('wait', True):
            return {'task': task, 'message': 'Queued. Poll progress with get_task_status.'}

        final = client.wait_task(task['id'], timeout=int(args.get('timeout_seconds') or 1800))
        result = {'task': final}
        if final.get('status') == 'done' and (src is not None or args.get('output_path')):
            dest = _default_output_path(src or Path(f'{task["id"]}.mp4'), args.get('output_path'))
            saved = client.download_output(task['id'], dest)
            result['saved_path'] = str(saved)
        return result

    if name == 'batch_remove_subtitles':
        folder = Path(args['folder_path'])
        files = _scan_folder(folder, recursive=bool(args.get('recursive', False)))
        if not files:
            return {'total': 0, 'items': [], 'message': 'No mp4/mov/m4v videos found in folder'}
        out_dir = Path(args['output_dir']) if args.get('output_dir') else (folder / 'erasesub-output')
        mode = args.get('mode') or 'auto'
        erase_scope = args.get('erase_scope') or 'subtitles'
        region = args.get('region')
        studio_project = bool(args.get('studio_project', False))
        project_id = args.get('project_id')
        concurrency = max(1, min(4, int(args.get('concurrency') or 2)))
        submitted = []
        errors = []

        def _submit_one(p: Path):
            return p, client.upload_file(
                p, mode=mode, region=region, erase_scope=erase_scope,
                studio_project=studio_project, project_id=project_id,
            )

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            fut_map = {pool.submit(_submit_one, p): p for p in files}
            for fut in as_completed(fut_map):
                src_p = fut_map[fut]
                try:
                    p, t = fut.result()
                    submitted.append({'source': str(p), 'task_id': t['id'], 'task': t})
                except Exception as exc:
                    errors.append({'source': str(src_p), 'error': str(exc)})

        if not args.get('wait', True):
            return {'total': len(files), 'submitted': submitted, 'errors': errors}

        deadline = time.time() + int(args.get('timeout_seconds') or 3600)
        results = []
        for item in submitted:
            left = max(10, int(deadline - time.time()))
            final = client.wait_task(item['task_id'], timeout=left)
            entry = {
                'source': item['source'],
                'task_id': item['task_id'],
                'status': final.get('status'),
                'error': final.get('error'),
                'free_redo_left': final.get('free_redo_left'),
            }
            if final.get('status') == 'done':
                src_p = Path(item['source'])
                dest = out_dir / f'{src_p.stem}-clean.mp4'
                saved = client.download_output(item['task_id'], dest)
                entry['saved_path'] = str(saved)
            results.append(entry)
        return {
            'total': len(files),
            'done': sum(1 for r in results if r['status'] == 'done'),
            'failed': sum(1 for r in results if r['status'] != 'done') + len(errors),
            'results': results,
            'upload_errors': errors,
        }

    if name == 'get_task_status':
        return client.get_task(args['task_id'])

    if name == 'redo_task':
        task = client.redo_task(
            args['task_id'],
            mode=args.get('mode') or 'region',
            region=args.get('region'),
            erase_scope=args.get('erase_scope'),
        )
        if not args.get('wait', True):
            return {'task': task}
        final = client.wait_task(task['id'])
        out = {'task': final}
        if final.get('status') == 'done' and args.get('output_path'):
            out['saved_path'] = str(client.download_output(task['id'], Path(args['output_path'])))
        return out

    if name == 'download_task_output':
        dest = Path(args['output_path'])
        if dest.is_dir() or str(args['output_path']).endswith(('/', '\\')):
            task = client.get_task(args['task_id'])
            stem = Path(task.get('name') or args['task_id']).stem
            dest = dest / f'{stem}-clean.mp4'
        saved = client.download_output(args['task_id'], dest)
        return {'saved_path': str(saved)}

    if name == 'extract_subtitles':
        return _extract_subtitles_impl(client, args)

    if name == 'manage_glossary':
        action = str(args.get('action') or '').strip().lower()
        if action == 'list_projects':
            return client.list_studio_projects()
        if action == 'get_project':
            pid = str(args.get('project_id') or '').strip()
            if not pid:
                raise ValueError('project_id is required for action="get_project"')
            res = client.list_studio_projects()
            for proj in (res.get('projects') or []):
                if str(proj.get('id') or '') == pid:
                    return {'ok': True, 'project': proj}
            raise ValueError(f'Project not found: {pid}')
        if action == 'save_project':
            payload = dict(args.get('project_data') or {})
            if args.get('project_id'):
                payload['id'] = str(args['project_id']).strip()
            if args.get('title'):
                payload['title'] = str(args['title']).strip()
            payload.setdefault('sourceLang', str(args.get('source_lang') or 'zh-Hans'))
            if args.get('glossary') is not None:
                payload['glossary'] = list(args['glossary'])
            return client.save_studio_project(payload)
        if action == 'extract':
            cues = args.get('cues') or []
            if not cues:
                raise ValueError('cues is required for action="extract"')
            existing = list(args.get('glossary') or [])
            if args.get('project_id') and not existing:
                existing = _load_project_glossary(client, args['project_id'])
            return client.extract_glossary(
                cues,
                target_lang=str(args.get('target_lang') or 'en-US'),
                existing_glossary=existing,
                ep_num=int(args.get('ep_num') or 1),
            )
        if action == 'scan_incremental':
            episodes = args.get('episodes') or []
            if not episodes:
                raise ValueError('episodes is required for action="scan_incremental"')
            existing = list(args.get('glossary') or [])
            if args.get('project_id') and not existing:
                existing = _load_project_glossary(client, args['project_id'])
            return client.scan_incremental_glossary(
                episodes,
                target_lang=str(args.get('target_lang') or 'en-US'),
                existing_glossary=existing,
                window_episodes=int(args.get('window_episodes') or 5),
            )
        raise ValueError(f'Unknown manage_glossary action: {action}')

    if name == 'translate_subtitles':
        target_lang = str(args['target_lang']).strip()
        source_lang = str(args.get('source_lang') or 'zh-Hans').strip()
        cues = args.get('cues')
        if not cues and args.get('srt_path'):
            cues = parse_srt(Path(args['srt_path']).read_text(encoding='utf-8'))
        if not cues:
            raise ValueError('Provide cues or srt_path to translate')
        norm_cues = []
        for idx, c in enumerate(cues, 1):
            norm_cues.append({
                'id': c.get('id', idx),
                'start': float(c.get('start') or 0.0),
                'end': float(c.get('end') or 0.0),
                'src': _cue_source_text(c),
                **({'speaker': str(c['speaker'])} if c.get('speaker') else {}),
            })
        glossary = []
        if args.get('project_id'):
            glossary.extend(_load_project_glossary(client, args['project_id']))
        if args.get('glossary'):
            glossary.extend(args['glossary'])
        res = client.translate_cues(
            norm_cues,
            target_lang=target_lang,
            source_lang=source_lang,
            glossary=glossary,
            duration_seconds=float(args.get('duration_seconds') or 0.0),
            extra_language=bool(args.get('extra_language', False)),
            srt_only=bool(args.get('srt_only', bool(args.get('srt_path') and not args.get('task_id')))),
            cps_limit=int(args.get('cps_limit') or 22),
            custom_prompt=args.get('custom_prompt'),
            task_id=args.get('task_id'),
        )
        tr_map = res.get('translations') or {}
        merged = []
        for c in norm_cues:
            txt = tr_map.get(str(c['id']), '')
            merged.append({**c, 'tr': {target_lang: txt}})
        if args.get('condense'):
            cond_input = [
                {'id': c['id'], 'start': c['start'], 'end': c['end'], 'src': c['src'], 'tr': c['tr'][target_lang]}
                for c in merged if c['tr'][target_lang]
            ]
            if cond_input:
                cres = client.condense_cues(cond_input, target_lang=target_lang,
                                            cps_limit=max(14, int(args.get('cps_limit') or 22) - 2),
                                            glossary=glossary)
                cmap = cres.get('translations') or {}
                for c in merged:
                    if str(c['id']) in cmap:
                        c['tr'][target_lang] = cmap[str(c['id'])]
        out = {
            'ok': True,
            'target_lang': target_lang,
            'translated_count': len(tr_map),
            'charged_seconds': res.get('chargedSeconds', 0.0),
            'multiplier': res.get('multiplier'),
            'billing_pool': res.get('billingPool', 'api'),
            'cues': merged,
        }
        if args.get('output_srt_path'):
            srt_p = Path(args['output_srt_path'])
            srt_p.parent.mkdir(parents=True, exist_ok=True)
            srt_text = format_srt(
                merged,
                mode=str(args.get('srt_format') or 'target'),
                target_lang=target_lang,
                bilingual_order=str(args.get('bilingual_order') or 'target_top'),
            )
            srt_p.write_text(srt_text, encoding='utf-8')
            out['output_srt_path'] = str(srt_p)
        return out

    if name == 'burn_subtitles':
        task_id = str(args['task_id']).strip()
        cues = args.get('cues')
        if not cues and args.get('srt_path'):
            cues = parse_srt(Path(args['srt_path']).read_text(encoding='utf-8'))
        if not cues:
            raise ValueError('Provide cues or srt_path to burn')
        burn_cues = _build_burn_cues(
            cues,
            target_lang=args.get('target_lang'),
            bilingual=bool(args.get('bilingual', False)),
            bilingual_order=str(args.get('bilingual_order') or 'target_top'),
        )
        if not burn_cues:
            raise ValueError('No non-empty subtitle cues to burn')
        res = client.burn_subtitles(
            task_id=task_id,
            cues=burn_cues,
            use_clean_master=bool(args.get('use_clean_master', True)),
            preset=args.get('preset') or 'viral-yellow',
            style=args.get('style'),
        )
        out = {
            'ok': True,
            'task_id': task_id,
            'burn_id': res.get('burnId'),
            'download_url': res.get('downloadUrl'),
            'retention_hours': res.get('retentionHours', 48),
        }
        if args.get('output_path') and res.get('burnId'):
            dest = Path(args['output_path'])
            if dest.is_dir() or str(args['output_path']).endswith(('/', '\\')):
                lang_tag = str(args.get('target_lang') or 'subtitled')
                dest = dest / f'{task_id}-{lang_tag}.mp4'
            saved = client.download_burn(res['burnId'], dest)
            out['saved_path'] = str(saved)
        return out

    if name == 'export_srt':
        action = str(args.get('action') or 'write').strip().lower()
        srt_p = Path(args['srt_path'])
        if action == 'read':
            if not srt_p.is_file():
                raise ValueError(f'SRT file not found: {srt_p}')
            parsed = parse_srt(srt_p.read_text(encoding='utf-8'))
            return {'ok': True, 'srt_path': str(srt_p), 'cue_count': len(parsed), 'cues': parsed}
        cues = args.get('cues') or []
        if not cues:
            raise ValueError('cues is required when action="write"')
        srt_p.parent.mkdir(parents=True, exist_ok=True)
        txt = format_srt(
            cues,
            mode=str(args.get('mode') or 'target'),
            target_lang=args.get('target_lang'),
            bilingual_order=str(args.get('bilingual_order') or 'target_top'),
        )
        srt_p.write_text(txt, encoding='utf-8')
        return {'ok': True, 'srt_path': str(srt_p), 'cue_count': len(cues)}

    if name == 'translate_video':
        target_lang = str(args['target_lang']).strip()
        source_lang = str(args.get('source_lang') or 'zh-Hans').strip()
        file_path = args.get('file_path')
        video_url = args.get('video_url')
        task_id = str(args.get('task_id') or '').strip()
        project_id = args.get('project_id')
        erase_hardsubs = bool(args.get('erase_hardsubs', True))
        src_path = Path(file_path) if file_path else None

        if not task_id:
            if bool(file_path) == bool(video_url):
                raise ValueError('Provide task_id, or exactly one of file_path or video_url')
            if file_path:
                submitted = client.upload_file(
                    src_path, mode='auto', erase_scope=args.get('erase_scope') or 'subtitles',
                    studio_project=True, project_id=project_id,
                )
            else:
                submitted = client.submit_url(
                    video_url, mode='auto', erase_scope=args.get('erase_scope') or 'subtitles',
                    studio_project=True, project_id=project_id,
                )
            final_task = client.wait_task(submitted['id'], timeout=int(args.get('timeout_seconds') or 1800))
            if final_task.get('status') != 'done':
                return {'ok': False, 'stage': 'remove_subtitles', 'task': final_task}
            task_id = final_task['id']
        else:
            final_task = client.get_task(task_id)

        duration_sec = float(final_task.get('duration') or 0.0)
        ext = _extract_subtitles_impl(client, {
            'task_id': task_id,
            'source': 'asr' if (not erase_hardsubs and args.get('use_asr', True)) else 'auto_fuse',
            'use_asr': bool(args.get('use_asr', False)),
        })
        cues = ext.get('cues') or []
        if not cues:
            return {'ok': False, 'stage': 'extract_subtitles', 'task_id': task_id, 'error': 'No subtitles extracted (try use_asr=true)'}

        default_srt = args.get('output_srt_path')
        if not default_srt and src_path is not None:
            default_srt = str(src_path.with_name(f'{src_path.stem}-{target_lang}.srt'))

        tr_res = handle_tool(client, 'translate_subtitles', {
            'cues': cues,
            'target_lang': target_lang,
            'source_lang': source_lang,
            'task_id': task_id,
            'project_id': project_id,
            'glossary': args.get('glossary'),
            'duration_seconds': duration_sec,
            'extra_language': False,
            'srt_only': False,
            'cps_limit': int(args.get('cps_limit') or 22),
            'custom_prompt': args.get('custom_prompt'),
            'condense': bool(args.get('condense', False)),
            'output_srt_path': default_srt,
            'srt_format': 'bilingual' if args.get('bilingual') else 'target',
            'bilingual_order': str(args.get('bilingual_order') or 'target_top'),
        })

        burn_out = None
        if args.get('burn_mp4', True):
            mp4_dest = _default_output_path(
                src_path or Path(f'{task_id}.mp4'),
                args.get('output_mp4_path'),
                suffix=f'-{target_lang}',
            )
            burn_out = handle_tool(client, 'burn_subtitles', {
                'task_id': task_id,
                'cues': tr_res['cues'],
                'target_lang': target_lang,
                'bilingual': bool(args.get('bilingual', False)),
                'bilingual_order': str(args.get('bilingual_order') or 'target_top'),
                'use_clean_master': erase_hardsubs,
                'preset': args.get('style_preset') or ('rtl-arabic' if target_lang.startswith('ar') else 'viral-yellow'),
                'style': args.get('style'),
                'output_path': str(mp4_dest),
            })

        return {
            'ok': True,
            'task_id': task_id,
            'target_lang': target_lang,
            'duration_seconds': duration_sec,
            'cue_count': len(tr_res['cues']),
            'extract_stats': ext.get('stats'),
            'asr_charged_seconds': ext.get('asr_charged_seconds', 0.0),
            'translate_charged_seconds': tr_res.get('charged_seconds', 0.0),
            'translate_multiplier': tr_res.get('multiplier'),
            'output_srt_path': tr_res.get('output_srt_path'),
            'burn_id': (burn_out or {}).get('burn_id'),
            'output_mp4_path': (burn_out or {}).get('saved_path'),
        }

    if name == 'contact_support':
        msg = str(args.get('message') or '').strip()
        if not msg:
            raise ValueError('message cannot be empty')
        thread_id = args.get('thread_id')
        if thread_id:
            res = client.reply_support_thread(int(thread_id), msg)
            return {'ok': True, 'thread_id': int(thread_id), 'reply': res.get('reply'),
                    'note': 'Follow-up delivered to EraseSub support. Check replies later with get_support_messages.'}
        res = client.create_support_thread(
            subject=args.get('subject') or 'MCP Support Request',
            message=msg,
            task_id=args.get('task_id'),
            contact=args.get('contact'),
        )
        thread = res.get('thread') or {}
        return {
            'ok': True,
            'thread_id': thread.get('id'),
            'thread': thread,
            'note': 'Support ticket opened and EraseSub human support has been alerted. Use get_support_messages(thread_id) to read replies.',
        }

    if name == 'get_support_messages':
        thread_id = args.get('thread_id')
        if thread_id:
            return client.get_support_thread(int(thread_id))
        return client.list_support_threads()

    raise ValueError(f'Unknown tool: {name}')


def _reply(msg_id, result=None, error=None):
    payload = {'jsonrpc': '2.0', 'id': msg_id}
    if error is not None:
        payload['error'] = error
    else:
        payload['result'] = result
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def serve_stdio(client_factory=None):
    factory = client_factory or (lambda: EraseSubClient(
        os.environ.get('ERASESUB_BASE_URL') or 'https://erasesub.com',
        os.environ.get('ERASESUB_API_KEY') or '',
        lang=os.environ.get('ERASESUB_LANG', 'en'),
    ))
    client = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        msg_id = req.get('id')
        method = req.get('method')
        params = req.get('params') or {}
        if method == 'notifications/initialized' or msg_id is None:
            continue
        try:
            if method == 'initialize':
                _reply(msg_id, {
                    'protocolVersion': PROTOCOL_VERSION,
                    'capabilities': {'tools': {}},
                    'serverInfo': SERVER_INFO,
                })
            elif method == 'ping':
                _reply(msg_id, {})
            elif method == 'tools/list':
                _reply(msg_id, {'tools': TOOLS})
            elif method == 'tools/call':
                tool_name = params.get('name')
                tool_args = params.get('arguments') or {}
                try:
                    if client is None:
                        client = factory()
                    data = handle_tool(client, tool_name, tool_args)
                    _reply(msg_id, {
                        'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False, indent=2)}],
                        'isError': False,
                    })
                except Exception as exc:
                    _reply(msg_id, {
                        'content': [{'type': 'text', 'text': f'Tool call failed: {exc}'}],
                        'isError': True,
                    })
            else:
                _reply(msg_id, error={'code': -32601, 'message': f'Method not found: {method}'})
        except Exception as exc:
            _reply(msg_id, error={'code': -32603, 'message': str(exc)})


def main():
    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding='utf-8')
    serve_stdio()


if __name__ == '__main__':
    main()
