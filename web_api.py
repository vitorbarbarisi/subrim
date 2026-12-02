"""Página web "subrim" (celular/tablet) servida pelo subrim_server.

  GET  /  e  /subrim             → web/subrim.html (Palavras · Frases ·
                                   Jogos · Manager)
  GET  /web/manifest.json        → manifest do "Adicionar à tela inicial"
  GET  /web/icon.png             → subrim_icon.png
  GET  /web/games                → {"games": [{name, created, size, done, total, pct}]}
                                   bundles do ditado (dictation/*_ditado_*.html),
                                   mais novo primeiro.
  GET  /web/game/<nome>          → o bundle, com um shim que sincroniza o
                                   progresso com o servidor
  POST /web/game/<nome>/progress {done: {source: 1, ...}} → {done, total}
  GET  /web/words?level=2        → {"words": [{word, correct_count}]} palavras da
                                   word-api com esse confidence_level, na ordem
                                   da API (aba Palavras)
  POST /web/words/<palavra>/correct {amount: 1}
                                 → {word, correct_count, confidence_level}
                                   soma acertos de escrita, como o visim
                                   (a word-api sobe o nível aos 10 e aos 20)
  GET  /web/words/<palavra>/frases
                                 → {word, frases: [{asset, line, chinese, portuguese}]}
                                   frases do warehouse com a palavra, sem
                                   duplicadas (carrossel da aba Palavras)
  GET  /web/words/<palavra>/frame/<asset>/<linha>.jpg
                                 → o frame com a legenda das Coleções do manager
                                   (640x480; ?full=1 na resolução do vídeo, para
                                   a tela cheia; ?scale=1.2 fonte da legenda,
                                   0.6–2.0; ?opaque=1 fundo opaco em vez de 50%)
  GET  /web/frases?seed=S[&after=CURSOR]
                                 → {total, next, frases: [{asset, line, chinese,
                                   portuguese, key}]} aba Frases: um frame por
                                   frase só com palavras dominadas e nota 5 ou
                                   indefinida, em ordem sorteada pelo seed, em
                                   lotes; ``next`` é o cursor do próximo (ou null).
                                   Sem ``after`` relê o warehouse.
  GET  /web/frases/frame/<asset>/<linha>.jpg
                                 → o frame, com os mesmos parâmetros de cima
  POST /web/frases/<asset>/<linha>/vista {chinese}
                                 → {changed} nota indefinida → 5 nesse frame
  POST /web/frases/<asset>/<linha>/acerto {chinese}
                                 → {changed} nota indefinida ou 5 → 6 em todos os
                                   frames com a mesma frase

O Manager da página usa os endpoints ``/mgr/*`` do manager_api, como o client
desktop.

Progresso dos jogos: o bundle guarda o que foi feito no ``localStorage`` do
navegador (``subrim.dictation.<impressão digital>`` → ``{source: 1}``). Servido
por aqui, ele ganha um shim que (1) une ao ``getItem`` o que o servidor já sabe
e (2) manda cada ``setItem`` para o servidor, que marca ``done: true`` no
``index.json`` da coleção de origem. Assim vale para os bundles já gerados, sem
regerar nada, e o arquivo continua funcionando offline. O progresso só soma:
nada é desmarcado. Bundle cuja coleção não está no servidor (renomeado ou
apagado) guarda o progresso em ``dictation/.progress/<bundle>.json``.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote

import word_vocab

REPO = Path(__file__).absolute().parent
WEB = REPO / "web"
DICTATION = REPO / "dictation"
PROGRESS_DIR = DICTATION / ".progress"
COLLECTION_DIRS = (REPO / "warehouse" / "collections",
                   REPO / "warehouse" / "text" / "collections")
BUNDLE_RE = re.compile(r"^(?P<col>.+)_ditado_\d+\.html$")
PAYLOAD_START = "window.__DICTATION__="

_write_lock = threading.Lock()
# {nome: ((mtime, size), [sources])} — reler 8 MB a cada listagem seria caro.
_sources_cache: dict[str, tuple] = {}
_cache_lock = threading.Lock()


# ── Bundles ───────────────────────────────────────────────────────────────────

def _bundles() -> dict[str, Path]:
    if not DICTATION.is_dir():
        return {}
    return {p.name: p for p in DICTATION.iterdir()
            if p.is_file() and BUNDLE_RE.match(p.name)}


def _bundle(name: str) -> Path:
    """Só nomes que existem de fato em dictation/ (nada de ../)."""
    p = _bundles().get(name)
    if p is None:
        raise LookupError(f"jogo não encontrado: {name}")
    return p


def _bundle_sources(p: Path) -> list[str]:
    st = p.stat()
    key = (st.st_mtime, st.st_size)
    with _cache_lock:
        hit = _sources_cache.get(p.name)
        if hit and hit[0] == key:
            return hit[1]
    text = p.read_text(encoding="utf-8")
    sources: list[str] = []
    i = text.find(PAYLOAD_START)
    if i >= 0:
        j = text.find(";</script>", i)
        try:
            items = json.loads(text[i + len(PAYLOAD_START):j])
            sources = [str(it.get("source") or "") for it in items if it.get("source")]
        except ValueError:
            sources = []
    with _cache_lock:
        _sources_cache[p.name] = (key, sources)
    return sources


def _collection_index(name: str) -> Path | None:
    """index.json da coleção que gerou o bundle.

    O nome do bundle é ``<pasta da coleção>_ditado_NN.html``; bundles renomeados
    à mão ganham um prefixo (``10A-…``), então vale também a coleção cujo nome é
    sufixo do nome — a mais longa, para não confundir coleções parecidas.
    """
    m = BUNDLE_RE.match(name)
    if not m:
        return None
    col = m.group("col")
    best = None
    for root in COLLECTION_DIRS:
        if not root.is_dir():
            continue
        for d in root.iterdir():
            if not (d / "index.json").is_file():
                continue
            if d.name == col:
                return d / "index.json"
            if col.endswith(d.name) and (best is None or len(d.name) > len(best.parent.name)):
                best = d / "index.json"
    return best


def _sidecar(name: str) -> Path:
    return PROGRESS_DIR / f"{name}.json"


def _done_set(name: str) -> set[str]:
    """Fontes já feitas, segundo o servidor (index.json ou sidecar)."""
    idx = _collection_index(name)
    try:
        if idx is not None:
            return {str(e.get("source")) for e in json.loads(idx.read_text(encoding="utf-8"))
                    if isinstance(e, dict) and e.get("done")}
        side = _sidecar(name)
        if side.is_file():
            return set(json.loads(side.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return set()


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def save_progress(name: str, done: dict) -> dict:
    p = _bundle(name)
    sources = set(_bundle_sources(p))
    novos = {str(s) for s, v in (done or {}).items() if v} & sources
    with _write_lock:
        idx = _collection_index(name)
        if idx is not None:
            entries = json.loads(idx.read_text(encoding="utf-8"))
            changed = False
            for e in entries:
                if isinstance(e, dict) and e.get("source") in novos and not e.get("done"):
                    e["done"] = True
                    changed = True
            if changed:
                _write_json(idx, entries)
        else:
            atual = _done_set(name)
            if not novos <= atual:
                PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
                _write_json(_sidecar(name), sorted(atual | novos))
    feitos = _done_set(name) & sources
    return {"done": len(feitos), "total": len(sources)}


def list_games() -> list[dict]:
    out = []
    for name, p in _bundles().items():
        st = p.stat()
        sources = _bundle_sources(p)
        done = len(_done_set(name) & set(sources))
        total = len(sources)
        out.append({"name": name, "created": st.st_mtime, "size": st.st_size,
                    "done": done, "total": total,
                    "pct": round(100 * done / total) if total else 0})
    out.sort(key=lambda g: (g["created"], g["name"]), reverse=True)
    return out


SHIM = """<script>
(function () {
  var NAME = %(name)s;
  var SERVER = %(done)s;
  var PREFIX = "subrim.dictation.";
  var S = Storage.prototype, get = S.getItem, set = S.setItem;
  function parse(raw) { try { return JSON.parse(raw) || {}; } catch (e) { return {}; } }
  S.getItem = function (k) {
    var v = get.call(this, k);
    if (this !== window.localStorage || String(k).indexOf(PREFIX) !== 0) return v;
    var d = parse(v);
    for (var s in SERVER) d[s] = 1;
    return JSON.stringify(d);
  };
  S.setItem = function (k, v) {
    set.call(this, k, v);
    if (this !== window.localStorage || String(k).indexOf(PREFIX) !== 0) return;
    var d = parse(v);
    for (var s in d) SERVER[s] = 1;
    fetch("/web/game/" + encodeURIComponent(NAME) + "/progress", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({done: SERVER}), keepalive: true
    }).catch(function () {});
  };
})();
</script>"""


def game_html(name: str) -> bytes:
    p = _bundle(name)
    done = {s: 1 for s in _done_set(name)}
    shim = SHIM % {"name": json.dumps(name, ensure_ascii=False),
                   "done": json.dumps(done, ensure_ascii=False).replace("<", "\\u003c")}
    html = p.read_text(encoding="utf-8")
    m = re.search(r"<head[^>]*>", html, re.IGNORECASE)
    at = m.end() if m else 0
    return (html[:at] + shim + html[at:]).encode("utf-8")


# ── Palavras (word-api) ───────────────────────────────────────────────────────

class WordApiError(RuntimeError):
    """A word-api não respondeu ou respondeu algo inesperado (→ HTTP 502)."""


def _word_api(method: str, path: str, payload: dict | None = None):
    """Chamada JSON à word-api; devolve (status, corpo decodificado ou None)."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(word_vocab.base_url() + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=word_vocab._timeout()) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, ValueError) as e:
        raise WordApiError(f"word-api indisponível: {e}") from e


def level_words(level: int) -> list[dict]:
    """Palavras com esse confidence_level, na ordem em que a word-api devolve."""
    if level not in (1, 2, 3):
        raise ValueError("level deve ser 1, 2 ou 3")
    status, payload = _word_api("GET", "/search?q=")
    if status != 200 or not isinstance(payload, list):
        raise WordApiError(f"word-api respondeu HTTP {status} no /search")
    out, seen = [], set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        word = (item.get("word") or "").strip()
        if not word_vocab.is_real_word(word) or word in seen:
            continue
        try:
            if int(item.get("confidence_level")) != level:
                continue
            count = max(0, int(item.get("correct_count") or 0))
        except (TypeError, ValueError):
            continue
        seen.add(word)
        out.append({"word": word, "correct_count": count})
    return out


def register_correct(word: str, amount: int = 1) -> dict:
    """Soma ``amount`` acertos ao correct_count da palavra (como o visim)."""
    if not word_vocab.is_real_word(word) or not 1 <= amount <= 50:
        raise ValueError("palavra ou amount inválido")
    status, payload = _word_api("POST", "/" + quote(word) + "/correct", {"amount": amount})
    if status == 404:
        raise LookupError(f"{word} não está na word-api")
    if status != 200 or not isinstance(payload, dict):
        raise WordApiError(f"word-api respondeu HTTP {status} no /correct")
    level = payload.get("confidence_level")
    if level == word_vocab.MASTERED_LEVEL:
        word_vocab.mastered_words(force=True)
    return {"word": word, "correct_count": payload.get("correct_count"),
            "confidence_level": level}


# ── Frases da palavra (carrossel de frames) ───────────────────────────────────
# A busca varre todos os *_base.txt do warehouse: guarda o resultado por palavra.
FRASES_TTL = 600
FRAME_LRU_MAX = 64
_frases_cache: dict[str, tuple[float, list[dict]]] = {}
_frases_lock = threading.Lock()
# {(palavra, asset, linha): jpeg}. Vale para um conjunto de dominadas: quando
# o word_vocab o renova, a ajuda (pinyin/glossário) do frame muda e o LRU zera.
_frames: "OrderedDict[tuple, bytes]" = OrderedDict()
_frames_mastered = None
_frames_lock = threading.Lock()


def _cb():
    import collection_builder   # cv2/Pillow: só carrega quando a aba pede frames
    return collection_builder


_frases_inflight: dict[str, threading.Lock] = {}
# Varreduras simultâneas (de palavras diferentes): poucas, para o carrossel
# não roubar a CPU dos jobs nem do resto do servidor.
_scan_slots = threading.BoundedSemaphore(2)


def _matches(word: str) -> list[dict]:
    """Frases da palavra. Pedidos simultâneos da mesma palavra (a lista e os
    frames chegam juntos) esperam uma única varredura em vez de repeti-la."""
    if not word_vocab.is_real_word(word):
        raise ValueError("palavra inválida")

    def cached():
        hit = _frases_cache.get(word)
        return hit[1] if hit and time.monotonic() - hit[0] < FRASES_TTL else None

    with _frases_lock:
        found = cached()
        if found is not None:
            return found
        flight = _frases_inflight.setdefault(word, threading.Lock())
    with flight:
        with _frases_lock:
            found = cached()
        if found is not None:
            return found
        try:
            with _scan_slots:
                cb = _cb()
                found = [m for m in cb.search(word, log_cb=lambda _m: None)
                         if cb.has_clean_sentence(m)]
                found, _ = cb.dedupe_sentences(found)
            with _frases_lock:
                _frases_cache[word] = (time.monotonic(), found)
                if len(_frases_cache) > 256:   # TTL vencido não fica para sempre
                    for k in [k for k, v in _frases_cache.items()
                              if time.monotonic() - v[0] >= FRASES_TTL]:
                        del _frases_cache[k]
        finally:
            with _frases_lock:
                _frases_inflight.pop(word, None)
        return found


def word_frases(word: str) -> dict:
    return {"word": word, "frases": [
        {"asset": m["asset"], "line": m["line_num"], "chinese": m["chinese"],
         "portuguese": m["portuguese"]} for m in _matches(word)]}


FRAME_SCALE_MIN, FRAME_SCALE_MAX = 0.6, 2.0   # os do painel das Coleções do manager


def frame_jpeg(word: str, asset: str, line: int, full: bool = False,
               scale: float = 1.0, opaque: bool = False) -> bytes:
    """Frame da frase com a legenda das Coleções do manager.

    ``full=False`` é o 640x480 do carrossel (render_preview "r36s"); ``full=True``
    é a resolução original do vídeo, a da tela cheia — como no manager.
    ``scale``/``opaque`` são os ajustes de leitura da tela cheia: multiplicam a
    fonte da legenda e da tradução e trocam o fundo de 50% por opaco.
    """
    def find():
        m = next((m for m in _matches(word) if m["asset"] == asset and m["line_num"] == line), None)
        if m is None:
            raise LookupError(f"{word} não está em {asset}:{line}")
        return m
    return _render_jpeg((word, asset, line), find, full, scale, opaque)


def _render_jpeg(ident: tuple, find, full: bool, scale: float, opaque: bool) -> bytes:
    """JPEG do match devolvido por ``find()``, passando pelo LRU."""
    global _frames_mastered
    scale = round(min(FRAME_SCALE_MAX, max(FRAME_SCALE_MIN, scale)), 1)
    style = None
    if scale != 1.0 or opaque:
        style = {"top_scale": scale, "bottom_scale": scale,
                 "top_opaque": opaque, "bottom_opaque": opaque}
    key = (*ident, full, scale, opaque)
    mastered = word_vocab.mastered_words()
    with _frames_lock:
        if mastered != _frames_mastered:
            _frames.clear()
            _frames_mastered = mastered
        if key in _frames:
            _frames.move_to_end(key)
            return _frames[key]
    m = find()
    with _scan_slots:   # render (ffmpeg/OpenCV) também é trabalho pesado
        img = _cb().render_preview(m, "original" if full else "r36s", style=style)
    if img is None:
        raise LookupError(f"não deu para renderizar {m['asset']}:{m['line_num']}")
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    data = buf.getvalue()
    with _frames_lock:
        _frames[key] = data
        while len(_frames) > FRAME_LRU_MAX:
            _frames.popitem(last=False)
    return data


# ── Frases dominadas (aba Frases) ─────────────────────────────────────────────
NOTA_VISTA = 5
NOTA_ACERTO = 6
FRASES_LOTE = 50
# {(asset, linha): match} de todas as frases só com palavras dominadas, com
# qualquer nota: um frame já acertado ainda precisa renderizar na página aberta.
_dominadas: dict[tuple, dict] | None = None
# Refazer o índice e gravar nota não se intercalam: senão um acerto gravado no
# meio da varredura sumiria do índice novo.
_dominadas_lock = threading.RLock()


def _dominadas_index(reload: bool = False) -> dict[tuple, dict]:
    global _dominadas
    if _dominadas is not None and not reload:
        return _dominadas
    with _dominadas_lock:
        if _dominadas is not None and not reload:
            return _dominadas
        mastered = word_vocab.mastered_words(force=True)
        if not mastered:
            raise WordApiError("word-api indisponível ou sem palavras dominadas")
        with _scan_slots:
            found = _cb().search_mastered(mastered, log_cb=lambda _m: None)
        for m in found:
            m["key"] = _cb().clean_chinese_only(m["chinese"])
        _dominadas = {(m["asset"], m["line_num"]): m for m in found}
        return _dominadas


def _hash(*parts) -> str:
    return hashlib.md5("\0".join(map(str, parts)).encode("utf-8")).hexdigest()


def dominadas_page(seed: str, after: str = "") -> dict:
    """Um lote de frases. A ordem é o hash de seed+frase e o cursor é esse hash:
    frases acertadas entre um lote e outro não fazem pular nem repetir nenhuma."""
    grupos: dict[str, list[dict]] = {}
    for m in _dominadas_index(reload=not after).values():
        if m["nota"] in (None, NOTA_VISTA):
            grupos.setdefault(m["key"], []).append(m)
    ordem = sorted((_hash(seed, key), key) for key in grupos)
    resto = [o for o in ordem if o[0] > after]
    lote = resto[:FRASES_LOTE]
    frases = []
    for _, key in lote:
        m = min(grupos[key], key=lambda m: _hash(seed, m["asset"], m["line_num"]))
        frases.append({"asset": m["asset"], "line": m["line_num"], "chinese": m["chinese"],
                       "portuguese": m["portuguese"], "key": key})
    return {"total": len(ordem), "frases": frases,
            "next": lote[-1][0] if len(resto) > len(lote) else None}


def dominada_jpeg(asset: str, line: int, full: bool = False,
                  scale: float = 1.0, opaque: bool = False) -> bytes:
    def find():
        m = _dominadas_index().get((asset, line))
        if m is None:
            raise LookupError(f"frase não encontrada: {asset}:{line}")
        return m
    # A frase entra na chave: se os períodos mudarem, a linha vira outra imagem.
    return _render_jpeg(("", asset, line, find()["chinese"]), find, full, scale, opaque)


def _set_nota(matches: list[dict], nota: int, only_from: tuple) -> int:
    por_asset: dict[str, list[dict]] = {}
    for m in matches:
        if m["nota"] in only_from:
            por_asset.setdefault(m["asset"], []).append(m)
    changed = 0
    for asset, ms in por_asset.items():
        changed += _cb().set_notes(asset, {m["line_num"]: nota for m in ms}, only_from=only_from,
                                   expect={m["line_num"]: m["chinese"] for m in ms})
        for m in ms:
            m["nota"] = nota
    return changed


def frase_vista(asset: str, line: int, chinese: str) -> dict:
    with _dominadas_lock:
        m = _dominadas_index().get((asset, line))
        if m is None or m["chinese"] != chinese:
            raise LookupError(f"frase não encontrada: {asset}:{line}")
        return {"changed": _set_nota([m], NOTA_VISTA, (None,))}


def frase_acerto(asset: str, line: int, chinese: str) -> dict:
    """Vale para a frase, não para o frame: as repetidas sobem junto."""
    with _dominadas_lock:
        key = _cb().clean_chinese_only(chinese)
        iguais = [m for m in _dominadas_index().values() if m["key"] == key]
        if not key or not iguais:
            raise LookupError(f"frase não encontrada: {asset}:{line}")
        return {"changed": _set_nota(iguais, NOTA_ACERTO, (None, NOTA_VISTA))}


# ── HTTP ──────────────────────────────────────────────────────────────────────

MANIFEST = {
    "name": "subrim", "short_name": "subrim", "start_url": "/subrim",
    "display": "standalone", "background_color": "#1c1c1e", "theme_color": "#1c1c1e",
    "icons": [{"src": "/web/icon.png", "sizes": "512x512", "type": "image/png"}],
}


def _send(h, status: int, data: bytes, ctype: str, cache: str = "no-cache") -> None:
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", cache)
    h.end_headers()
    h.wfile.write(data)


def _frame_opts(h) -> tuple[bool, float, bool]:
    """(full, scale, opaque) da query de um frame."""
    qs = parse_qs(h.path.partition("?")[2])
    scale = float((qs.get("scale") or ["1"])[0])   # inválido → 400
    if scale != scale:   # NaN
        raise ValueError("scale inválido")
    return (qs.get("full") or ["0"])[0] == "1", scale, (qs.get("opaque") or ["0"])[0] == "1"


def handle_get(h) -> bool:
    path = h.path.partition("?")[0]
    if path in ("/", "/subrim", "/subrim/"):
        _send(h, 200, (WEB / "subrim.html").read_bytes(), "text/html; charset=utf-8")
        return True
    if not path.startswith("/web/"):
        return False
    try:
        if path == "/web/games":
            h._json(200, {"games": list_games()})
        elif path == "/web/words":
            qs = parse_qs(h.path.partition("?")[2])
            try:
                level = int((qs.get("level") or ["2"])[0])
            except ValueError:
                level = 0
            h._json(200, {"words": level_words(level)})
        elif mf := re.match(r"^/web/words/([^/]+)/frases$", path):
            h._json(200, word_frases(unquote(mf.group(1))))
        elif mj := re.match(r"^/web/words/([^/]+)/frame/([^/]+)/(\d+)\.jpg$", path):
            _send(h, 200, frame_jpeg(unquote(mj.group(1)), unquote(mj.group(2)),
                                     int(mj.group(3)), *_frame_opts(h)),
                  "image/jpeg", "max-age=600")
        elif path == "/web/frases":
            qs = parse_qs(h.path.partition("?")[2])
            h._json(200, dominadas_page((qs.get("seed") or [""])[0], (qs.get("after") or [""])[0]))
        elif md := re.match(r"^/web/frases/frame/([^/]+)/(\d+)\.jpg$", path):
            _send(h, 200, dominada_jpeg(unquote(md.group(1)), int(md.group(2)), *_frame_opts(h)),
                  "image/jpeg", "max-age=600")
        elif path == "/web/manifest.json":
            _send(h, 200, json.dumps(MANIFEST).encode(), "application/manifest+json")
        elif path == "/web/icon.png":
            _send(h, 200, (REPO / "subrim_icon.png").read_bytes(), "image/png", "max-age=86400")
        elif path.startswith("/web/game/"):
            _send(h, 200, game_html(unquote(path[len("/web/game/"):])),
                  "text/html; charset=utf-8", "no-store")
        else:
            h._json(404, {"error": "not found"})
    except LookupError as e:
        h._json(404, {"error": str(e)})
    except ValueError as e:
        h._json(400, {"error": str(e)})
    except WordApiError as e:
        h._json(502, {"error": str(e)})
    except Exception as e:  # noqa: BLE001
        h._json(500, {"error": f"{type(e).__name__}: {e}"})
    return True


def handle_post(h, body: dict) -> bool:
    path = h.path.partition("?")[0]
    if not path.startswith("/web/"):
        return False
    m = re.match(r"^/web/game/(.+)/progress$", path)
    mw = re.match(r"^/web/words/(.+)/correct$", path)
    mf = re.match(r"^/web/frases/([^/]+)/(\d+)/(vista|acerto)$", path)
    try:
        if mf:
            marcar = frase_vista if mf.group(3) == "vista" else frase_acerto
            h._json(200, marcar(unquote(mf.group(1)), int(mf.group(2)), str(body.get("chinese") or "")))
        elif mw:
            try:
                amount = int(body.get("amount", 1))
            except (TypeError, ValueError):
                amount = 0
            h._json(200, register_correct(unquote(mw.group(1)), amount))
        elif m:
            done = body.get("done")
            if not isinstance(done, dict):
                h._json(400, {"error": "esperado {done: {source: 1}}"})
            else:
                h._json(200, save_progress(unquote(m.group(1)), done))
        else:
            h._json(404, {"error": "not found"})
    except LookupError as e:
        h._json(404, {"error": str(e)})
    except ValueError as e:
        h._json(400, {"error": str(e)})
    except WordApiError as e:
        h._json(502, {"error": str(e)})
    except Exception as e:  # noqa: BLE001
        h._json(500, {"error": f"{type(e).__name__}: {e}"})
    return True
