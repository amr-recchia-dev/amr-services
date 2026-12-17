"""
voice_cockpit_engine.py - Motore AI Vocale Universale (Schema-Aware) per le 8 Nuove Schede Monday AMR
=====================================================================================================
Gestisce:
- Introspezione dinamica di TUTTE le colonne, i label ammessi, i gruppi e gli utenti delle 8 nuove schede NEW.
- Blocco assoluto (FORBIDDEN_BOARDS) sulle 6 vecchie schede attualmente in uso.
- Permessi granulari (RBAC) basati sul profilo PIN aziendale (user_auth.py).
- Trascrizione multilingua nativa con Gemini Flash (Italiano + Arabo / Darija / Tunisino).
- Pianificazione strutturata multi-colonna / multi-scheda (update, create, move_group, query in lettura).
- Validazione deterministica di ogni tipo di colonna Monday prima della conferma 1-tap.
- Esecuzione sicura tramite action_token monouso con possibilità di deselezionare singole modifiche.
"""

from __future__ import annotations
import os
import re
import json
import time
import uuid
import base64
import difflib
import logging
import datetime
import threading
import zoneinfo
import requests
from dotenv import load_dotenv

from user_auth import AUTH_USERS, get_user_by_pin

load_dotenv()
logger = logging.getLogger("voice_cockpit")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [COCKPIT] %(message)s")

MONDAY_TOKEN = os.getenv("MONDAY_API_TOKEN")
MONDAY_API_URL = "https://api.monday.com/v2"
TZ_ROME = zoneinfo.ZoneInfo("Europe/Rome")

# ═══════════════════════════════════════════════════════════════════════════
# SICUREZZA ASSOLUTA: WHITELIST 8 NUOVE SCHEDE + BLACKLIST 6 VECCHIE SCHEDE
# ═══════════════════════════════════════════════════════════════════════════
FORBIDDEN_BOARDS = {
    "1865049112",  # Vecchia COMMERCIALE
    "1865197409",  # Vecchia GESTIONE PROGETTI
    "1865050352",  # Vecchia PRODUZIONE
    "1988908927",  # Vecchia PROGETTAZIONE
    "1865824381",  # Vecchia AMMINISTRAZIONE
    "1853605641",  # Vecchia LOGISTICA
    "1811152353",  # Vecchia CONTESTAZIONI
}

NEW_BOARDS_CATALOG: dict[str, dict] = {
    "2133436509": {
        "id": "2133436509",
        "name": "NEW COMMERCIALE",
        "short": "Commerciale",
        "order": 1,
        "access": "commercial",
        "commessa_col": "text_mm51yvbk",
        "primary_status_col": "label_mkn37zp7",
        "date_col": "date4",
    },
    "5089194104": {
        "id": "5089194104",
        "name": "PROGETTAZIONE NEW",
        "short": "Progettazione",
        "order": 2,
        "access": "management",
        "commessa_col": "text_mm7nfz5s",
        "primary_status_col": "color_mkrmmwmw",
        "date_col": "date_mm7navx4",
    },
    "2136092569": {
        "id": "2136092569",
        "name": "GESTIONE PROGETTI NEW",
        "short": "Gestione Progetti",
        "order": 3,
        "access": "management",
        "commessa_col": "text_mm51yk45",
        "primary_status_col": "color_mm45raj9",
        "date_col": "date4",
    },
    "5086546323": {
        "id": "5086546323",
        "name": "TAGLIO E FRESA",
        "short": "Taglio & Fresa",
        "order": 4,
        "access": "all",
        "commessa_col": "text_mkvq6d5t",
        "primary_status_col": "color_mkwq254a",
        "date_col": "date_mkwq7a73",
    },
    "5088215890": {
        "id": "5088215890",
        "name": "FINITURE",
        "short": "Finiture",
        "order": 5,
        "access": "all",
        "commessa_col": "text_mkvq6d5t",
        "primary_status_col": "color_mkwq254a",
        "date_col": "date_mkwq7a73",
    },
    "5110293635": {
        "id": "5110293635",
        "name": "CQ & IMBALLAGGIO",
        "short": "CQ & Imballo",
        "order": 6,
        "access": "all",
        "commessa_col": "text_mma266ad",
        "primary_status_col": "color_mma2b1z4",
        "date_col": "date_mma2rp9",
    },
    "5110293640": {
        "id": "5110293640",
        "name": "LOGISTICA NEW",
        "short": "Logistica",
        "order": 7,
        "access": "all",
        "commessa_col": "text_mma25cp",
        "primary_status_col": "color_mma2tsaw",
        "date_col": "date_mma2b5xq",
    },
    "5107455153": {
        "id": "5107455153",
        "name": "AMMINISTRAZIONE NEW",
        "short": "Amministrazione",
        "order": 8,
        "access": "commercial",
        "commessa_col": "text_mm8y3t4q",
        "primary_status_col": "color_mm8yk54d",
        "date_col": "date_mm8ymb9n",
    },
}

EDITABLE_COLUMN_TYPES = {
    "status",
    "dropdown",
    "date",
    "timeline",
    "numbers",
    "text",
    "long_text",
    "email",
    "phone",
    "link",
    "people",
}

# Cache & Pending Action Store
_cache_lock = threading.RLock()
_schema_cache: dict = {"data": {}, "ts": 0.0}
_users_cache: dict = {"data": [], "ts": 0.0}
_items_cache: dict[str, dict] = {}  # board_id -> {"items": [...], "ts": float}

_pending_lock = threading.Lock()
_pending_plans: dict[str, dict] = {}  # token -> plan dict

SCHEMA_TTL = 300.0
USERS_TTL = 600.0
ITEMS_TTL = 25.0
PENDING_TTL = 600.0


def _monday_headers() -> dict:
    return {
        "Authorization": os.getenv("MONDAY_API_TOKEN") or MONDAY_TOKEN or "",
        "API-Version": "2024-10",
        "Content-Type": "application/json",
    }


def monday_query(query: str, variables: dict | None = None) -> dict:
    """Wrapper sicuro verso Monday.com GraphQL: blocca qualsiasi riferimento alle 6 vecchie board."""
    for fb in FORBIDDEN_BOARDS:
        if fb in query or (variables and any(fb in str(v) for v in variables.values())):
            raise ValueError(f"SICUREZZA: accesso negato alla vecchia scheda protetta {fb}")

    payload: dict = {"query": query}
    if variables:
        payload["variables"] = variables

    for attempt in range(3):
        try:
            resp = requests.post(MONDAY_API_URL, headers=_monday_headers(), json=payload, timeout=25)
            if resp.status_code == 200:
                data = resp.json()
                if "errors" in data:
                    logger.warning("Monday API errors: %s", data["errors"])
                return data
            time.sleep(1.5 * (attempt + 1))
        except Exception as e:
            logger.error("Monday request error (attempt %d): %s", attempt + 1, e)
            time.sleep(1.5)
    return {}


# ═══════════════════════════════════════════════════════════════════════════
# RBAC: PERMESSI SULLE 8 NUOVE SCHEDE PER RUOLO / PIN
# ═══════════════════════════════════════════════════════════════════════════

# Whitelist esplicita per NEW COMMERCIALE (2133436509) e AMMINISTRAZIONE NEW (5107455153):
# Solo Gary (ordini@), Massimo (info@), Alessandro (amministrazione@) + Tech Admin (riccardo.g@)
COMMERCIAL_ALLOWED_EMAILS = {
    "ordini@amrrecchia.it",
    "info@amrrecchia.it",
    "amministrazione@amrrecchia.it",
    "riccardo.g@zaffiroweb.com",
}

# Organizer autorizzati a organizzare squadra, assegnare compiti e gestire carichi in produzione:
# Maurizio Nordio & Mauro Piccolotto (Responsabili Produzione — Verbale n° 10), Gary, Massimo, Alessandro + Riccardo
ORGANIZER_EMAILS = {
    "produzione@amrrecchia.it",      # Maurizio Nordio (4682)
    "mauropiccolotto@gmail.com",     # Mauro Piccolotto (1537)
    "mauro@amrrecchia.it",           # Mauro Piccolotto (nuova email aziendale)
    "ordini@amrrecchia.it",          # Gary Innocente (6198)
    "info@amrrecchia.it",            # Massimo Recchia (9276)
    "amministrazione@amrrecchia.it", # Alessandro Recchia (4921)
    "riccardo.g@zaffiroweb.com",     # Riccardo Gazzola (8359)
}

TEAM_DIRECTORY = [
    {"label": "Giovanni Fregona", "name": "Giovanni Fregona", "department": "Taglio e Fresa", "aliases": ["giovanni", "giovi", "fregona"], "monday_id": None},
    {"label": "Mauro Piccolotto", "name": "Mauro Piccolotto", "department": "Taglio e Fresa", "aliases": ["mauro", "piccolotto"], "monday_id": None},
    {"label": "Mohammed Draij (Momo)", "name": "Mohammed Draij", "department": "Taglio e Fresa", "aliases": ["momo", "mohammed", "draij"], "monday_id": None},
    {"label": "Jamal Sriti", "name": "Jamal Sriti", "department": "Verniciatura / Finiture", "aliases": ["jamal", "sriti"], "monday_id": "78744209"},
    {"label": "Francesca Semenzin", "name": "Francesca Semenzin", "department": "Finiture", "aliases": ["francesca", "semenzin"], "monday_id": None},
    {"label": "Antonio Ambrosino", "name": "Antonio Ambrosino", "department": "HSE & Sicurezza", "aliases": ["antonio", "ambrosino"], "monday_id": "78115008"},
    {"label": "3D Team AMR", "name": "3D Team AMR", "department": "Progettazione 3D", "aliases": ["3d", "andrea", "marchetto", "disegnatore"], "monday_id": "71533963"},
    {"label": "Maurizio Nordio", "name": "Maurizio Nordio", "department": "Capo Produzione", "aliases": ["maurizio", "nordio"], "monday_id": "71533503"},
    {"label": "Gary Innocente", "name": "Gary Innocente", "department": "Commerciale", "aliases": ["gary", "innocente"], "monday_id": "71489364"},
    {"label": "Massimo Recchia", "name": "Massimo Recchia", "department": "Commerciale", "aliases": ["massimo"], "monday_id": "71533482"},
    {"label": "Alessandro Recchia", "name": "Alessandro Recchia", "department": "Amministrazione", "aliases": ["alessandro", "ale"], "monday_id": "71478506"},
    {"label": "Riccardo Gazzola", "name": "Riccardo Gazzola", "department": "Digital & CQ", "aliases": ["riccardo", "gazzola"], "monday_id": "71533914"},
]

# Configurazione operativa delle 6 schede NEW per Assegnazione Compiti & Tempi di Lavoro
BOARD_WORK_CONFIG: dict[str, dict] = {
    "5089194104": {
        "board_name": "PROGETTAZIONE NEW",
        "short": "Progettazione",
        "assignees_col": "dropdown_mma3bzdv",
        "instructions_col": "long_text_mma3f5jg",
        "time_total_col": "text_mma3g42t",
        "priority_col": "color_mma3z3j1",
        "timeline_col": None,
        "phases": [
            {"id": "disegno", "label": "Disegno / Bozza CAD", "status_col": "color_mkrm1ccx", "time_col": "text_mma3g42t", "people_col": "person", "start_label": "In corso", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "esecutivo", "label": "Disegno Esecutivo", "status_col": "color_mkrmmwmw", "time_col": "text_mma3g42t", "people_col": "multiple_person_mma3byag", "start_label": "In corso", "done_label": "Esecutivo Ok", "blocked_label": "Da Revisionare"},
        ],
    },
    "2136092569": {
        "board_name": "GESTIONE PROGETTI NEW",
        "short": "Gestione Progetti",
        "assignees_col": "dropdown_mma3fd3a",
        "instructions_col": "long_text_mma3dnte",
        "time_total_col": "text_mma3v7cn",
        "priority_col": "color_mknssm0t",
        "timeline_col": "timerange_mkvkv498",
        "phases": [
            {"id": "generale", "label": "Avanzamento Commessa", "status_col": "color_mm45raj9", "time_col": "text_mma3v7cn", "people_col": "multiple_person_mknmf28d", "start_label": "In corso", "done_label": "Fatto", "blocked_label": "Bloccato"},
        ],
    },
    "5086546323": {
        "board_name": "TAGLIO E FRESA",
        "short": "Taglio & Fresa",
        "assignees_col": "dropdown_mma38brt",
        "instructions_col": "long_text_mma3t74g",
        "time_total_col": "text_mma39yk9",
        "priority_col": "color_mkwqwf0x",
        "timeline_col": "timerange_mkwqbb63",
        "phases": [
            {"id": "generale", "label": "Stato Reparto Taglio/Fresa", "status_col": "color_mkwq254a", "time_col": "text_mma39yk9", "people_col": "multiple_person_mky7ybzt", "start_label": "In produzione", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "pantografo", "label": "Pantografo", "status_col": "color_mm6wbsx6", "time_col": "text_mm6wgnhe", "people_col": "multiple_person_mm6wp87z", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "taglierina", "label": "Taglierina", "status_col": "color_mm6wgk9e", "time_col": "text_mm6werzq", "people_col": "multiple_person_mm6wmx06", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "frese", "label": "Frese e Assemblaggio", "status_col": "color_mm6wjwvr", "time_col": "text_mm6wfxj8", "people_col": "multiple_person_mm6wz2r8", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "imballo", "label": "Assemblaggio e Imballo", "status_col": "color_mm6w81nf", "time_col": "text_mm6w9vp7", "people_col": "multiple_person_mm6wtanf", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
        ],
    },
    "5088215890": {
        "board_name": "FINITURE",
        "short": "Finiture",
        "assignees_col": "dropdown_mma3ffmf",
        "instructions_col": "long_text_mma3dhkx",
        "time_total_col": "text_mma3n3k2",
        "priority_col": "color_mkwqwf0x",
        "timeline_col": "timerange_mkwqbb63",
        "phases": [
            {"id": "generale", "label": "Stato Reparto Finiture", "status_col": "color_mkwq254a", "time_col": "text_mma3n3k2", "people_col": "multiple_person_mkwqyj4v", "start_label": "In produzione", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "resine", "label": "Resine", "status_col": "color_mm6w7av0", "time_col": "text_mm6wa1rk", "people_col": "multiple_person_mm6wnwfp", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "carteggiatura", "label": "Carteggiatura", "status_col": "color_mm6w4v44", "time_col": "text_mm6w8jdw", "people_col": "multiple_person_mm6w2dmw", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "colore", "label": "Colore / Finitura", "status_col": "color_mm6wztyf", "time_col": "text_mm6wpeck", "people_col": "multiple_person_mm6wk5zj", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
            {"id": "cantiere", "label": "Cantieri / Installazioni", "status_col": "color_mm6wve59", "time_col": "text_mm6w293y", "people_col": "multiple_person_mm6wky4f", "start_label": "In svolgimento", "done_label": "Fatto", "blocked_label": "Bloccato"},
        ],
    },
    "5110293635": {
        "board_name": "CQ & IMBALLAGGIO",
        "short": "CQ & Imballo",
        "assignees_col": "dropdown_mma3k5dw",
        "instructions_col": "long_text_mma3xrw4",
        "time_total_col": "text_mma3pmvh",
        "priority_col": "color_mma26qq4",
        "timeline_col": None,
        "phases": [
            {"id": "cq", "label": "Controllo Qualità", "status_col": "color_mma2b1z4", "time_col": "text_mma3pmvh", "people_col": "multiple_person_mma2c94z", "start_label": "IN CORSO", "done_label": "APPROVATO", "blocked_label": "DA REVISIONARE"},
            {"id": "imballaggio", "label": "Imballaggio", "status_col": "color_mma2ewt0", "time_col": "text_mma3pmvh", "people_col": "multiple_person_mma2c94z", "start_label": "IN CORSO", "done_label": "IMBALLATO", "blocked_label": "DA FARE"},
        ],
    },
    "5110293640": {
        "board_name": "LOGISTICA NEW",
        "short": "Logistica",
        "assignees_col": "dropdown_mma3jwqr",
        "instructions_col": "long_text_mma327ec",
        "time_total_col": "text_mma394fp",
        "priority_col": None,
        "timeline_col": None,
        "phases": [
            {"id": "consegna", "label": "Spedizione / Consegna", "status_col": "color_mma2tsaw", "time_col": "text_mma394fp", "people_col": None, "start_label": "Spedito / In Transito", "done_label": "Consegnato", "blocked_label": "Bloccato"},
        ],
    },
}


def can_user_organize(user: dict | None) -> bool:
    """True solo per Maurizio Nordio, Gary Innocente, Massimo Recchia, Alessandro Recchia e Riccardo Gazzola."""
    if not user:
        return False
    email = (user.get("email") or "").strip().lower()
    return email in ORGANIZER_EMAILS


def get_user_role_tier(user: dict | None) -> str:
    """Restituisce 'commercial', 'management' oppure 'operator'."""
    if not user:
        return "none"
    email = (user.get("email") or "").strip().lower()
    if email in COMMERCIAL_ALLOWED_EMAILS:
        return "commercial"
    if email in ORGANIZER_EMAILS:
        return "management"
    dept = (user.get("department") or "").lower()
    if any(k in dept for k in ("capo produzione", "progettazione", "direzione", "responsabile e preposto")):
        return "management"
    return "operator"


def get_allowed_board_ids(user: dict | None) -> list[str]:
    """Restituisce l'elenco ordinato degli ID delle nuove board accessibili all'utente."""
    tier = get_user_role_tier(user)
    if tier == "none":
        return []
    allowed = []
    for bid, meta in sorted(NEW_BOARDS_CATALOG.items(), key=lambda kv: kv[1]["order"]):
        acc = meta["access"]
        if tier == "commercial":
            allowed.append(bid)
        elif tier == "management" and acc in ("management", "all"):
            allowed.append(bid)
        elif tier == "operator" and acc == "all":
            allowed.append(bid)
    return allowed


def can_access_new_board(user: dict | None, board_id: str) -> tuple[bool, str]:
    bid = str(board_id)
    if bid in FORBIDDEN_BOARDS:
        return False, "Questa è una vecchia scheda protetta: il Cockpit Vocale opera esclusivamente sulle 8 nuove schede."
    if bid not in NEW_BOARDS_CATALOG:
        return False, f"Scheda {bid} non presente tra le 8 nuove schede gestite."
    if bid in get_allowed_board_ids(user):
        return True, ""
    bname = NEW_BOARDS_CATALOG[bid]["name"]
    uname = (user or {}).get("name", "Utente")
    return False, f"Accesso riservato: '{uname}' non è autorizzato a leggere o modificare la scheda {bname}."


# ═══════════════════════════════════════════════════════════════════════════
# INTROSPEZIONE DINAMICA SCHEMA + UTENTI + COMMESSE
# ═══════════════════════════════════════════════════════════════════════════

def _parse_column_options(col_type: str, settings_str: str) -> list[str]:
    """Estrae i label ammessi per colonne status e dropdown."""
    if not settings_str:
        return []
    try:
        s = json.loads(settings_str)
    except Exception:
        return []
    if col_type == "status":
        labels = s.get("labels") or {}
        if isinstance(labels, dict):
            return [str(v).strip() for v in labels.values() if str(v).strip()]
    elif col_type == "dropdown":
        labels = s.get("labels") or []
        if isinstance(labels, list):
            return [str(x.get("name", "")).strip() for x in labels if isinstance(x, dict) and str(x.get("name", "")).strip()]
    return []


def get_board_schemas(force: bool = False) -> dict[str, dict]:
    """Restituisce lo schema completo (gruppi + tutte le colonne + label ammessi) di tutte le 8 nuove board."""
    with _cache_lock:
        now = time.time()
        if not force and _schema_cache["data"] and (now - _schema_cache["ts"]) < SCHEMA_TTL:
            return _schema_cache["data"]

    ids_list = [int(b) for b in NEW_BOARDS_CATALOG.keys()]
    q = f"""
    query {{
      boards(ids: {json.dumps(ids_list)}) {{
        id
        name
        groups {{ id title color }}
        columns {{ id title type settings_str }}
      }}
    }}
    """
    res = monday_query(q)
    boards = res.get("data", {}).get("boards", [])
    schemas: dict[str, dict] = {}
    for b in boards:
        bid = str(b["id"])
        if bid not in NEW_BOARDS_CATALOG:
            continue
        meta = NEW_BOARDS_CATALOG[bid]
        cols_list = []
        cols_by_id = {}
        for c in b.get("columns", []):
            ctype = c.get("type", "")
            opts = _parse_column_options(ctype, c.get("settings_str") or "")
            col_obj = {
                "id": c["id"],
                "title": c["title"],
                "type": ctype,
                "editable": ctype in EDITABLE_COLUMN_TYPES,
                "options": opts,
            }
            cols_list.append(col_obj)
            cols_by_id[c["id"]] = col_obj

        groups_list = [{"id": g["id"], "title": g["title"], "color": g.get("color", "")} for g in b.get("groups", [])]
        schemas[bid] = {
            **meta,
            "groups": groups_list,
            "groups_by_id": {g["id"]: g for g in groups_list},
            "columns": cols_list,
            "columns_by_id": cols_by_id,
        }

    with _cache_lock:
        if schemas:
            _schema_cache["data"] = schemas
            _schema_cache["ts"] = time.time()
        return _schema_cache["data"]


def get_workspace_users(force: bool = False) -> list[dict]:
    """Restituisce gli utenti reali Monday.com per popolare le colonne 'people'."""
    with _cache_lock:
        now = time.time()
        if not force and _users_cache["data"] and (now - _users_cache["ts"]) < USERS_TTL:
            return _users_cache["data"]

    q = "query { users(limit: 100) { id name email enabled } }"
    res = monday_query(q)
    users = []
    for u in res.get("data", {}).get("users", []):
        if u.get("enabled", True):
            users.append({
                "id": str(u["id"]),
                "name": (u.get("name") or "").strip(),
                "email": (u.get("email") or "").strip().lower(),
            })
    with _cache_lock:
        if users:
            _users_cache["data"] = users
            _users_cache["ts"] = time.time()
        return _users_cache["data"]


def invalidate_board_cache(board_id: str | None = None) -> None:
    with _cache_lock:
        if board_id:
            _items_cache.pop(str(board_id), None)
        else:
            _items_cache.clear()


def get_board_items(board_id: str, force: bool = False) -> list[dict]:
    """Legge gli elementi attivi di una delle 8 nuove board (con cache breve 25s)."""
    bid = str(board_id)
    if bid not in NEW_BOARDS_CATALOG:
        return []
    with _cache_lock:
        entry = _items_cache.get(bid)
        if not force and entry and (time.time() - entry["ts"]) < ITEMS_TTL:
            return entry["items"]

    q = f"""
    query {{
      boards(ids: [{bid}]) {{
        items_page(limit: 500) {{
          items {{
            id
            name
            updated_at
            group {{ id title }}
            column_values {{
              id
              text
              value
              type
              column {{ title }}
            }}
          }}
        }}
      }}
    }}
    """
    res = monday_query(q)
    boards = res.get("data", {}).get("boards", [])
    raw_items = (boards[0].get("items_page") or {}).get("items", []) if boards else []
    meta = NEW_BOARDS_CATALOG[bid]
    items = []
    for it in raw_items:
        cols_map = {}
        cols_detail = []
        for cv in it.get("column_values", []):
            cid = cv["id"]
            txt = (cv.get("text") or "").strip()
            cols_map[cid] = {
                "id": cid,
                "title": (cv.get("column") or {}).get("title") or cid,
                "type": cv.get("type") or "",
                "text": txt,
                "value": cv.get("value"),
            }
            cols_detail.append(cols_map[cid])

        commessa = (cols_map.get(meta["commessa_col"], {}).get("text") or "").strip()
        primary_status = (cols_map.get(meta["primary_status_col"], {}).get("text") or "").strip()
        due_date = (cols_map.get(meta["date_col"], {}).get("text") or "").strip()

        items.append({
            "id": str(it["id"]),
            "name": (it.get("name") or "").strip(),
            "board_id": bid,
            "board_name": meta["name"],
            "group_id": (it.get("group") or {}).get("id") or "",
            "group_title": (it.get("group") or {}).get("title") or "",
            "commessa": commessa,
            "primary_status": primary_status,
            "due_date": due_date,
            "updated_at": it.get("updated_at") or "",
            "columns": cols_detail,
            "columns_by_id": cols_map,
            "monday_url": f"https://amr-srl.monday.com/boards/{bid}/pulses/{it['id']}",
        })

    # Ordina i più recenti in alto
    items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    with _cache_lock:
        _items_cache[bid] = {"items": items, "ts": time.time()}
    return items


def get_cockpit_bootstrap(user: dict, board_id: str | None = None, force: bool = False) -> dict:
    """Restituisce l'elenco delle board autorizzate, lo schema e gli item della board attiva."""
    allowed_ids = get_allowed_board_ids(user)
    schemas = get_board_schemas(force=force)
    boards_summary = []
    for bid in allowed_ids:
        sc = schemas.get(bid)
        if not sc:
            continue
        boards_summary.append({
            "id": bid,
            "name": sc["name"],
            "short": sc["short"],
            "order": sc["order"],
            "access": sc["access"],
            "groups": sc["groups"],
            "columns": sc["columns"],
            "monday_url": f"https://amr-srl.monday.com/boards/{bid}",
        })

    active_bid = str(board_id) if (board_id and str(board_id) in allowed_ids) else (allowed_ids[0] if allowed_ids else "")
    active_items = get_board_items(active_bid, force=force) if active_bid else []
    # Rimuovi columns_by_id dal payload JSON per risparmiare banda
    clean_items = [{k: v for k, v in it.items() if k != "columns_by_id"} for it in active_items]

    return {
        "ok": True,
        "user": {
            "name": user.get("name"),
            "department": user.get("department"),
            "label": user.get("label"),
            "role_tier": get_user_role_tier(user),
            "is_commercial": (user.get("email") or "").strip().lower() in COMMERCIAL_ALLOWED_EMAILS,
            "can_organize": can_user_organize(user),
        },
        "boards": boards_summary,
        "active_board_id": active_bid,
        "items": clean_items,
        "workspace_users": get_workspace_users(),
    }


def get_commessa_full_summary(user: dict, board_id: str, item_id: str) -> dict:
    """
    Restituisce il riepilogo completo 360° di una commessa:
    - Tutte le colonne (valori live), i file allegati con link e gli ultimi 15 commenti/updates dell'item selezionato.
    - Lo stato della stessa commessa (match per codice COMM-... o nome) su TUTTE le altre schede NEW autorizzate all'utente.
    """
    bid = str(board_id).strip()
    iid = str(item_id).strip()
    ok_acc, acc_err = can_access_new_board(user, bid)
    if not ok_acc:
        return {"ok": False, "error": acc_err}

    q = f"""
    query {{
      items(ids: ["{iid}"]) {{
        id
        name
        created_at
        updated_at
        group {{ id title }}
        board {{ id name }}
        assets {{ id name file_extension public_url url }}
        updates(limit: 15) {{
          id
          text_body
          created_at
          creator {{ name }}
        }}
        column_values {{
          id
          text
          value
          type
          column {{ title }}
        }}
      }}
    }}
    """
    res = monday_query(q)
    items = (res.get("data") or {}).get("items") or []
    if not items:
        return {"ok": False, "error": f"Commessa #{iid} non trovata."}

    it = items[0]
    real_bid = str((it.get("board") or {}).get("id") or bid)
    ok_acc2, acc_err2 = can_access_new_board(user, real_bid)
    if not ok_acc2:
        return {"ok": False, "error": acc_err2}

    meta = NEW_BOARDS_CATALOG[real_bid]
    cols_filled = []
    cols_empty = []
    commessa_code = ""
    primary_status = ""
    due_date = ""

    for cv in it.get("column_values", []):
        cid = cv["id"]
        ctype = cv.get("type") or ""
        if ctype in ("subtasks", "button", "direct_doc"):
            continue
        title = (cv.get("column") or {}).get("title") or cid
        txt = (cv.get("text") or "").strip()
        # Per colonne link/file estrai eventuale URL leggibile
        if cid == meta["commessa_col"]:
            commessa_code = txt
        if cid == meta["primary_status_col"]:
            primary_status = txt
        if cid == meta["date_col"]:
            due_date = txt

        entry = {"id": cid, "title": title, "type": ctype, "text": txt}
        if txt:
            cols_filled.append(entry)
        else:
            cols_empty.append(entry)

    # Mappa trasversale 360° su tutte le altre schede NEW autorizzate all'utente
    item_name_low = (it.get("name") or "").strip().lower()
    cross_boards = []
    for obid in get_allowed_board_ids(user):
        ometa = NEW_BOARDS_CATALOG[obid]
        if obid == real_bid:
            cross_boards.append({
                "board_id": obid,
                "board_name": ometa["name"],
                "short": ometa["short"],
                "item_id": str(it["id"]),
                "status": primary_status or "—",
                "group_title": (it.get("group") or {}).get("title") or "",
                "due_date": due_date,
                "is_current": True,
                "monday_url": f"https://amr-srl.monday.com/boards/{obid}/pulses/{it['id']}",
            })
            continue

        oitems = get_board_items(obid)
        found = None
        if commessa_code:
            found = next((x for x in oitems if (x.get("commessa") or "").strip().lower() == commessa_code.lower()), None)
        if not found and item_name_low:
            found = next((x for x in oitems if (x.get("name") or "").strip().lower() == item_name_low), None)
        if found:
            cross_boards.append({
                "board_id": obid,
                "board_name": ometa["name"],
                "short": ometa["short"],
                "item_id": found["id"],
                "status": found["primary_status"] or "—",
                "group_title": found["group_title"],
                "due_date": found["due_date"],
                "is_current": False,
                "monday_url": found["monday_url"],
            })

    assets = [
        {
            "id": str(a.get("id") or ""),
            "name": a.get("name") or "File",
            "ext": (a.get("file_extension") or "").lstrip(".").upper(),
            "url": a.get("public_url") or a.get("url") or "",
        }
        for a in (it.get("assets") or [])
    ]

    updates = [
        {
            "id": str(u.get("id") or ""),
            "author": ((u.get("creator") or {}).get("name") or "Sistema").strip(),
            "created_at": (u.get("created_at") or "")[:16].replace("T", " "),
            "text": (u.get("text_body") or "").strip(),
        }
        for u in (it.get("updates") or [])
        if (u.get("text_body") or "").strip()
    ]

    return {
        "ok": True,
        "item": {
            "id": str(it["id"]),
            "name": (it.get("name") or "").strip(),
            "board_id": real_bid,
            "board_name": meta["name"],
            "board_short": meta["short"],
            "group_id": (it.get("group") or {}).get("id") or "",
            "group_title": (it.get("group") or {}).get("title") or "",
            "commessa": commessa_code,
            "primary_status": primary_status,
            "due_date": due_date,
            "created_at": (it.get("created_at") or "")[:10],
            "updated_at": (it.get("updated_at") or "")[:16].replace("T", " "),
            "monday_url": f"https://amr-srl.monday.com/boards/{real_bid}/pulses/{it['id']}",
            "columns_filled": cols_filled,
            "columns_empty": cols_empty,
            "assets": assets,
            "updates": updates,
            "cross_boards": cross_boards,
        },
    }


# ═══════════════════════════════════════════════════════════════════════════
# TRASCRIZIONE AUDIO MULTILINGUA (ITALIANO + ARABO / DARIJA / TUNISINO)
# ═══════════════════════════════════════════════════════════════════════════

def _build_commesse_hint_for_user(user: dict) -> str:
    allowed = get_allowed_board_ids(user)
    names = []
    seen = set()
    for bid in allowed:
        for it in get_board_items(bid)[:40]:
            nm = it["name"]
            cm = it["commessa"]
            key = nm.lower()
            if key not in seen:
                seen.add(key)
                names.append(f"{nm} ({cm})" if cm else nm)
            if len(names) >= 70:
                break
        if len(names) >= 70:
            break
    return ", ".join(names)


def transcribe_audio_multilingual(audio_bytes: bytes, mime_type: str, user: dict) -> dict:
    """Trascrive audio (Italiano, Arabo, Darija, Tunisino) via Gemini Flash con vocabolario AMR."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"text": "", "transcription": "", "language": "it", "error": "GEMINI_API_KEY mancante"}
    if len(audio_bytes) < 400:
        return {"text": "", "transcription": "", "language": "it", "error": "Audio troppo breve"}

    raw_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
    clean_mime = "audio/webm"
    for candidate in ("audio/mp4", "audio/webm", "audio/ogg", "audio/wav", "audio/aac", "audio/mpeg"):
        if candidate.split("/")[1] in raw_mime:
            clean_mime = candidate
            break

    b64_audio = base64.b64encode(audio_bytes).decode("utf-8")
    hint = _build_commesse_hint_for_user(user)
    staff_names = ", ".join(sorted({u["name"] for u in AUTH_USERS.values() if u["name"] != "Operatore Produzione"}))

    prompt = (
        "Sei il trascrittore vocale industriale dell'azienda italiana AMR Recchia S.r.l.\n"
        "Schede gestionali: NEW COMMERCIALE, PROGETTAZIONE NEW, GESTIONE PROGETTI NEW, TAGLIO E FRESA, FINITURE, CQ & IMBALLAGGIO, LOGISTICA NEW, AMMINISTRAZIONE NEW.\n"
        f"Dipendenti AMR: {staff_names}.\n"
        f"Commesse attive recenti: {hint}.\n"
        "L'operatore può parlare in italiano, in arabo (standard o dialetto marocchino/darija o tunisino) o misto.\n"
        "Restituisci ESCLUSIVAMENTE un JSON valido:\n"
        '{"language": "it"|"ar"|"mixed", "transcription": "trascrizione letterale nella lingua originale", "italian_translation": "traduzione fedele e chiara in italiano con nomi esatti di commesse, schede, colonne, date, cifre e stati"}\n'
        "Se l'audio è già in italiano, 'italian_translation' coincide con 'transcription'."
    )

    for model in ("gemini-2.5-flash", "gemini-3.1-flash-lite-preview", "gemini-flash-lite-latest", "gemini-flash-latest"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": clean_mime, "data": b64_audio}},
                    {"text": prompt},
                ]
            }],
            "generationConfig": {"temperature": 0.1, "response_mime_type": "application/json"},
        }
        try:
            resp = requests.post(url, json=payload, timeout=25)
            if resp.status_code == 200:
                parts = resp.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
                if parts:
                    txt = (parts[0].get("text") or "").strip()
                    parsed = json.loads(txt)
                    trans = (parsed.get("transcription") or "").strip()
                    it_txt = (parsed.get("italian_translation") or trans).strip()
                    lang = parsed.get("language") or "it"
                    return {"text": it_txt, "transcription": trans or it_txt, "language": lang}
        except Exception as e:
            logger.warning("Gemini audio (%s) errore: %s", model, e)

    return {"text": "", "transcription": "", "language": "it", "error": "Trascrizione non riuscita"}


def transcribe_search_query(audio_bytes: bytes, mime_type: str, user: dict) -> dict:
    """
    Trascrive una breve richiesta vocale per la barra di ricerca del Cockpit
    estrendo solo il termine di ricerca pulito (cliente, codice commessa, stato o gruppo).
    """
    tr = transcribe_audio_multilingual(audio_bytes, mime_type, user)
    raw_it = (tr.get("text") or "").strip()
    if not raw_it:
        return {"ok": False, "query": "", "error": tr.get("error") or "Nessuna voce rilevata."}

    # Rimuove verbi/prefissi vocali comuni ("cerca...", "trova...", "mostrami...", "commessa...")
    cleaned = re.sub(
        r"^(?:cerca|cercami|trova|trovami|filtra|mostra|mostrami|apri|vedi|fammi\s+vedere)\s+(?:la\s+|il\s+|le\s+|i\s+|l')?(?:commessa\s+|progetto\s+|cliente\s+|scheda\s+)?",
        "",
        raw_it,
        flags=re.IGNORECASE,
    ).strip(" .,:;?!\"'")
    cleaned = cleaned or raw_it

    # Controlla anche corrispondenze rapide su tutte le board autorizzate (per ricerca cross-board)
    q_low = cleaned.lower()
    cross_hits = []
    for bid in get_allowed_board_ids(user):
        items = get_board_items(bid)
        cnt = sum(
            1 for it in items
            if q_low in (f"{it['name']} {it['commessa']} {it['group_title']} {it['primary_status']}").lower()
        )
        if cnt > 0:
            cross_hits.append({
                "board_id": bid,
                "board_name": NEW_BOARDS_CATALOG[bid]["name"],
                "short": NEW_BOARDS_CATALOG[bid]["short"],
                "count": cnt,
            })

    return {
        "ok": True,
        "query": cleaned,
        "raw_text": raw_it,
        "transcription": tr.get("transcription") or raw_it,
        "language": tr.get("language") or "it",
        "cross_hits": cross_hits,
    }


def translate_text_if_arabic(text: str) -> dict:
    """Se il testo digitato contiene caratteri arabi, lo traduce in italiano."""
    if not text or not re.search(r"[\u0600-\u06FF]", text):
        return {"text": text, "transcription": text, "language": "it"}
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"text": text, "transcription": text, "language": "ar"}
    prompt = (
        f'Traduci in italiano operativo per AMR Recchia (gestione commesse Monday) questa frase araba: "{text}". '
        'Rispondi solo JSON: {"italian_translation": "..."}'
    )
    for model in ("gemini-2.5-flash", "gemini-3.1-flash-lite-preview", "gemini-flash-lite-latest", "gemini-flash-latest"):
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            r = requests.post(url, json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "response_mime_type": "application/json"},
            }, timeout=12)
            if r.status_code == 200:
                parsed = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
                it_t = (parsed.get("italian_translation") or text).strip()
                return {"text": it_t, "transcription": text, "language": "ar"}
        except Exception:
            continue
    return {"text": text, "transcription": text, "language": "ar"}


# ═══════════════════════════════════════════════════════════════════════════
# VALIDAZIONE DETERMINISTICA COLONNE MONDAY
# ═══════════════════════════════════════════════════════════════════════════

def _best_label_match(raw_value: str, options: list[str]) -> str | None:
    if not raw_value or not options:
        return None
    val_clean = str(raw_value).strip()
    low = val_clean.lower()
    for opt in options:
        if opt.lower() == low:
            return opt
    # Sinonimi comuni di produzione/commerciale
    synonyms = {
        "ok": ["APPROVATO", "Fatto", "FATTO", "Bozza Ok", "Esecutivo Ok", "SI"],
        "sì": ["SI", "si"],
        "si": ["SI", "si"],
        "finito": ["Fatto", "FATTO"],
        "completato": ["Fatto", "FATTO"],
        "iniziato": ["In svolgimento", "In produzione", "In corso", "IN CORSO"],
        "in corso": ["In corso", "IN CORSO", "In svolgimento", "In produzione"],
        "spedito": ["Spedito / In Transito", "In Transito"],
        "in transito": ["In Transito", "Spedito / In Transito"],
        "pagato": ["PAGATA", "PAGATO"],
        "pagata": ["PAGATA"],
        "fatta": ["FATTA", "FATTO", "Fatto"],
        "emesso": ["FATTO", "DDT PRONTO"],
        "firmato": ["FIRMATO", "DDT FIRMATO"],
        "approvato": ["APPROVATO", "Approvato"],
        "imballato": ["IMBALLATO"],
        "consegnato": ["Consegnato"],
        "urgente": ["URGENTE", "MOLTO ALTA", "⚠️️ Molto alta"],
        "alta": ["ALTA", "Alta"],
        "media": ["MEDIA", "Normale", "Medio"],
        "bassa": ["BASSA", "Bassa", "Base"],
    }
    if low in synonyms:
        for cand in synonyms[low]:
            for opt in options:
                if opt.lower() == cand.lower():
                    return opt
    # Substring match
    for opt in options:
        if low in opt.lower() or opt.lower() in low:
            return opt
    # Difflib fallback
    matches = difflib.get_close_matches(low, [o.lower() for o in options], n=1, cutoff=0.6)
    if matches:
        for opt in options:
            if opt.lower() == matches[0]:
                return opt
    return None


def _resolve_monday_people(raw_val, workspace_users: list[dict]) -> tuple[dict | None, str]:
    """Risolve uno o più nomi/email/ID in payload Monday people {'personsAndTeams': [...]}."""
    names = raw_val if isinstance(raw_val, list) else [x.strip() for x in re.split(r"[,;&]+", str(raw_val)) if x.strip()]
    resolved_ids = []
    resolved_labels = []

    # Alias rapidi per soprannomi aziendali
    nicknames = {
        "momo": "mohammed",
        "giovi": "giovanni",
        "ale": "alessandro",
        "max": "massimo",
        "ricky": "riccardo",
        "riccardo": "riccardo",
        "andrea": "3d",
        "marchetto": "3d",
    }

    for token in names:
        t_low = str(token).strip().lower()
        t_low = nicknames.get(t_low, t_low)
        matched = None
        for u in workspace_users:
            if u["id"] == str(token).strip() or u["email"] == t_low or u["name"].lower() == t_low:
                matched = u
                break
        if not matched:
            for u in workspace_users:
                if t_low in u["name"].lower() or t_low in u["email"]:
                    matched = u
                    break
        if not matched:
            # Cerca anche in AUTH_USERS per recuperare monday_id
            for au in AUTH_USERS.values():
                if au.get("monday_id") and (t_low in au["name"].lower() or t_low in (au.get("email") or "").lower()):
                    matched = {"id": str(au["monday_id"]), "name": au["name"]}
                    break
        if matched and matched["id"] not in resolved_ids:
            resolved_ids.append(matched["id"])
            resolved_labels.append(matched["name"])

    if not resolved_ids:
        return None, ""
    return (
        {"personsAndTeams": [{"id": int(uid), "kind": "person"} for uid in resolved_ids]},
        ", ".join(resolved_labels),
    )


def validate_and_format_column_value(col_meta: dict, raw_value, workspace_users: list[dict]) -> tuple[bool, object, str, str]:
    """
    Valida e formatta un valore per una colonna Monday.
    Ritorna: (ok, monday_json_value, human_display_value, error_reason)
    """
    ctype = col_meta["type"]
    title = col_meta["title"]

    if ctype == "status":
        matched = _best_label_match(str(raw_value), col_meta.get("options", []))
        if not matched:
            return False, None, "", f"Valore '{raw_value}' non ammesso per '{title}'. Ammessi: {', '.join(col_meta.get('options', []))}"
        return True, {"label": matched}, matched, ""

    if ctype == "dropdown":
        raw_list = raw_value if isinstance(raw_value, list) else [x.strip() for x in str(raw_value).split(",") if x.strip()]
        opts = col_meta.get("options", [])
        final_labels = []
        for item in raw_list:
            m = _best_label_match(str(item), opts) if opts else str(item).strip()
            final_labels.append(m or str(item).strip())
        if not final_labels:
            return False, None, "", f"Nessun valore valido per dropdown '{title}'"
        return True, {"labels": final_labels}, ", ".join(final_labels), ""

    if ctype == "date":
        s = str(raw_value).strip()[:10]
        try:
            datetime.date.fromisoformat(s)
            return True, {"date": s}, s, ""
        except Exception:
            return False, None, "", f"Data non valida '{raw_value}' per '{title}' (atteso YYYY-MM-DD)"

    if ctype == "timeline":
        if isinstance(raw_value, dict):
            d_from = str(raw_value.get("from", "")).strip()[:10]
            d_to = str(raw_value.get("to", "")).strip()[:10]
        else:
            parts = re.findall(r"\d{4}-\d{2}-\d{2}", str(raw_value))
            d_from = parts[0] if len(parts) >= 1 else ""
            d_to = parts[1] if len(parts) >= 2 else d_from
        try:
            datetime.date.fromisoformat(d_from)
            datetime.date.fromisoformat(d_to)
            return True, {"from": d_from, "to": d_to}, f"{d_from} → {d_to}", ""
        except Exception:
            return False, None, "", f"Intervallo date non valido '{raw_value}' per '{title}'"

    if ctype == "numbers":
        s = str(raw_value).strip().replace("€", "").replace("EUR", "").replace(" ", "")
        # Gestisce sia 4.800,50 sia 4800.50
        if "," in s and "." in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", ".")
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        if not m:
            return False, None, "", f"Numero non valido '{raw_value}' per '{title}'"
        num_str = m.group(0)
        return True, num_str, num_str, ""

    if ctype == "text":
        s = str(raw_value).strip()
        return True, s, s, ""

    if ctype == "long_text":
        s = str(raw_value).strip()
        return True, {"text": s}, s, ""

    if ctype == "email":
        s = str(raw_value).strip()
        if "@" not in s:
            return False, None, "", f"Email non valida '{s}'"
        return True, {"email": s, "text": s}, s, ""

    if ctype == "phone":
        clean = "".join(ch for ch in str(raw_value) if ch.isdigit() or ch == "+")
        if not clean:
            return False, None, "", f"Telefono non valido '{raw_value}'"
        return True, {"phone": clean, "countryShortName": "IT"}, clean, ""

    if ctype == "link":
        url = str(raw_value).strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return True, {"url": url, "text": url}, url, ""

    if ctype == "people":
        payload, disp = _resolve_monday_people(raw_value, workspace_users)
        if not payload:
            return False, None, "", f"Utente Monday '{raw_value}' non trovato per '{title}'"
        return True, payload, disp, ""

    return False, None, "", f"Colonna '{title}' (tipo '{ctype}') non è modificabile via comando vocale"


# ═══════════════════════════════════════════════════════════════════════════
# PLANNER AI UNIVERSALE (ANTEPRIMA SICURA — ZERO SCRITTURE SU MONDAY)
# ═══════════════════════════════════════════════════════════════════════════

def _build_planner_context(user: dict, active_board_id: str | None, active_item_id: str | None) -> tuple[str, dict, dict]:
    """Costruisce il contesto compatto ma 100% completo per Gemini (schema di tutte le board autorizzate + commesse)."""
    allowed_ids = get_allowed_board_ids(user)
    schemas = get_board_schemas()
    users = get_workspace_users()

    boards_ctx = []
    all_items_by_id: dict[str, dict] = {}
    items_index = []

    for bid in allowed_ids:
        sc = schemas.get(bid)
        if not sc:
            continue
        editable_cols = []
        for c in sc["columns"]:
            if c["editable"]:
                col_entry = {"id": c["id"], "title": c["title"], "type": c["type"]}
                if c["options"]:
                    col_entry["options"] = c["options"]
                editable_cols.append(col_entry)
        boards_ctx.append({
            "board_id": bid,
            "board_name": sc["name"],
            "groups": [{"id": g["id"], "title": g["title"]} for g in sc["groups"]],
            "editable_columns": editable_cols,
        })

        items = get_board_items(bid)
        for it in items[:45]:
            all_items_by_id[f"{bid}:{it['id']}"] = it
            summary = {
                "board_id": bid,
                "board_name": sc["name"],
                "item_id": it["id"],
                "name": it["name"],
                "commessa": it["commessa"],
                "group": it["group_title"],
                "status": it["primary_status"],
                "due_date": it["due_date"],
            }
            # Includi anche i campi compilati più utili per domande vocali (es. budget, colli, tracking, consegna, CQ, DDT)
            extra = {}
            for cid, cobj in it["columns_by_id"].items():
                if cobj["text"] and cid not in (sc["commessa_col"], sc["primary_status_col"], sc["date_col"]):
                    if cobj["type"] in ("status", "date", "timeline", "numbers", "text", "people") and len(cobj["text"]) <= 60:
                        extra[cobj["title"]] = cobj["text"]
            if extra:
                summary["fields"] = extra
            items_index.append(summary)

    now_rome = datetime.datetime.now(TZ_ROME)
    weekday_it = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"][now_rome.weekday()]

    context_obj = {
        "today_iso": now_rome.date().isoformat(),
        "today_weekday": weekday_it,
        "current_user": {
            "name": user.get("name"),
            "department": user.get("department"),
            "role_tier": get_user_role_tier(user),
        },
        "ui_focus": {
            "active_board_id": active_board_id or "",
            "active_item_id": active_item_id or "",
        },
        "workspace_users": [{"id": u["id"], "name": u["name"]} for u in users],
        "authorized_boards": boards_ctx,
        "active_items": items_index,
    }
    return json.dumps(context_obj, ensure_ascii=False), schemas, all_items_by_id


def plan_voice_command(
    spoken_text: str,
    user: dict,
    original_text: str | None = None,
    detected_lang: str = "it",
    active_board_id: str | None = None,
    active_item_id: str | None = None,
) -> dict:
    """
    Analizza un comando vocale (o domanda) con Gemini Flash e costruisce un piano validato
    SENZA eseguire nessuna modifica su Monday.com.
    """
    if not original_text:
        tr = translate_text_if_arabic(spoken_text)
        spoken_text = tr["text"]
        original_text = tr["transcription"]
        detected_lang = tr["language"]

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"ok": False, "error": "GEMINI_API_KEY non configurata sul server."}

    allowed_ids = get_allowed_board_ids(user)
    if not allowed_ids:
        return {"ok": False, "error": "Nessuna scheda autorizzata per questo profilo."}

    ctx_json, schemas, all_items_by_id = _build_planner_context(user, active_board_id, active_item_id)
    workspace_users = get_workspace_users()
    is_arabic = detected_lang in ("ar", "mixed") or bool(re.search(r"[\u0600-\u06FF]", original_text or ""))

    system_prompt = f"""Sei l'assistente AI del Cockpit Vocale di AMR Recchia S.r.l. per gestire le 8 NUOVE schede Monday.com.
Devi interpretare il comando vocale o la domanda dell'utente usando ESCLUSIVAMENTE le board, i gruppi, le colonne (con i loro exact column_id e exact options) e gli elementi presenti nel CONTESTO JSON qui sotto.

REGOLE TASSATIVE:
1. Scegli l'intent esatto:
   - "query": l'utente fa una domanda di lettura/stato/report (es. "a che punto è...", "cosa parte questa settimana?", "quali commesse sono bloccate?", "quanti budget aperti abbiamo?"). Non propone modifiche.
   - "update": l'utente vuole modificare una o più colonne, spostare di gruppo, rinominare o aggiungere una nota/commento a una o più commesse esistenti.
   - "create": l'utente vuole creare una NUOVA commessa/elemento su una delle schede autorizzate.
   - "clarify": la commessa nominata è ambigua (esistono più item con nome simile e non è chiaro quale) oppure manca un'informazione indispensabile.
2. Usa SEMPRE gli esatti `board_id`, `item_id`, `column_id`, `group_id` del contesto.
3. Per le colonne `status` e `dropdown`, scegli SEMPRE uno dei valori esatti presenti in `options`.
4. Per le colonne `date`, usa SEMPRE `YYYY-MM-DD` (risolvi "oggi", "domani", "venerdì", "20 gennaio" rispetto a `today_iso`).
5. Per le colonne `timeline` (es. `Giorni di Produzione`), restituisci `{{"from": "YYYY-MM-DD", "to": "YYYY-MM-DD"}}`.
6. Se l'utente ha selezionato una commessa nella UI (`ui_focus.active_item_id`) e NON nomina un'altra commessa o scheda diversa (es. dice "metti priorità alta e consegna il 28 dicembre"), applica la modifica a `ui_focus.active_board_id` / `ui_focus.active_item_id`. Se invece nomina esplicitamente una commessa o una scheda diversa, segui SEMPRE ciò che ha detto!
7. Se l'utente nomina una commessa presente su più schede (es. Piazzetta sia su GP NEW che su TAGLIO E FRESA) ma menziona una colonna specifica di una scheda (es. "Resine fatto" -> FINITURE, "Pantografo fatto" -> TAGLIO E FRESA, "DDT fatto" -> AMMINISTRAZIONE NEW, "Tracking BRT" -> LOGISTICA NEW, "2 colli, CQ approvato" -> CQ & IMBALLAGGIO, "Esecutivo ok" -> PROGETTAZIONE NEW, "Preventivo accettato" -> NEW COMMERCIALE, "Giorni di produzione" -> GESTIONE PROGETTI NEW), scegli AUTOMATICAMENTE la scheda corretta senza chiedere chiarimenti!
8. Se l'utente chiede di fare modifiche su una scheda NON presente in `authorized_boards` (es. un operaio chiede di modificare AMMINISTRAZIONE NEW o NEW COMMERCIALE), restituisci `intent: "clarify"` spiegando chiaramente che il suo profilo non ha i permessi per quella scheda.
9. {"Siccome l'utente ha parlato in arabo, fornisci anche 'answer_ar' / 'summary_ar' in arabo chiaro oltre all'italiano." if is_arabic else "Rispondi in italiano chiaro e conciso."}

FORMATO JSON OBBLIGATORIO DI RISPOSTA:
{{
  "intent": "update" | "create" | "query" | "clarify",
  "summary_it": "breve sintesi di 1 frase di cosa hai capito / trovato",
  "summary_ar": "",
  "answer_it": "risposta dettagliata (obbligatoria se intent=query o clarify)",
  "answer_ar": "",
  "matched_items": [
    {{"board_id": "...", "item_id": "...", "name": "...", "commessa": "...", "status": "..."}}
  ],
  "candidates": [
    {{"board_id": "...", "board_name": "...", "item_id": "...", "name": "...", "commessa": "..."}}
  ],
  "actions": [
    {{
      "action_type": "update" | "create",
      "board_id": "...",
      "item_id": "... (obbligatorio se update, vuoto se create)",
      "item_name": "... (nome attuale o nome nuovo item se create)",
      "rename_to": "... (opzionale solo se l'utente chiede di rinominare l'elemento)",
      "move_to_group_id": "... (opzionale solo se spostamento gruppo o gruppo target per create)",
      "changes": [
        {{"column_id": "...", "value": "valore singolo oppure dict {{from,to}} per timeline oppure lista per dropdown/people"}}
      ],
      "comment": "... (opzionale: nota/messaggio da aggiungere negli aggiornamenti della commessa)"
    }}
  ]
}}

CONTESTO JSON:
{ctx_json}

COMANDO UTENTE (italiano): "{spoken_text}"
"""

    raw_plan = None
    last_err = ""
    for model in ("gemini-2.5-flash", "gemini-3.1-flash-lite-preview", "gemini-flash-lite-latest", "gemini-flash-latest"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": system_prompt}]}],
            "generationConfig": {"temperature": 0.1, "response_mime_type": "application/json"},
        }
        try:
            r = requests.post(url, json=payload, timeout=30)
            if r.status_code == 200:
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                raw_plan = json.loads(txt)
                logger.info("🤖 Planner completato con modello %s (intent=%s)", model, raw_plan.get("intent"))
                break
            last_err = f"{model} HTTP {r.status_code}: {r.text[:160]}"
            logger.warning("Planner fallback: %s", last_err)
        except Exception as e:
            last_err = f"{model}: {e}"
            logger.warning("Planner exception: %s", last_err)

    if not raw_plan:
        return {
            "ok": False,
            "transcription": original_text,
            "italian_translation": spoken_text,
            "language": detected_lang,
            "error": f"Impossibile interpretare il comando ({last_err})",
        }

    intent = raw_plan.get("intent") or "clarify"
    base_resp = {
        "ok": True,
        "intent": intent,
        "language": detected_lang,
        "transcription": original_text,
        "italian_translation": spoken_text,
        "summary_it": raw_plan.get("summary_it") or "",
        "summary_ar": raw_plan.get("summary_ar") or "",
        "answer_it": raw_plan.get("answer_it") or "",
        "answer_ar": raw_plan.get("answer_ar") or "",
    }

    if intent == "query":
        matched = []
        for m in raw_plan.get("matched_items") or []:
            bid = str(m.get("board_id", ""))
            iid = str(m.get("item_id", ""))
            if bid in allowed_ids:
                it_obj = all_items_by_id.get(f"{bid}:{iid}")
                matched.append({
                    "board_id": bid,
                    "board_name": NEW_BOARDS_CATALOG[bid]["name"],
                    "item_id": iid,
                    "name": (it_obj["name"] if it_obj else m.get("name", "")),
                    "commessa": (it_obj["commessa"] if it_obj else m.get("commessa", "")),
                    "status": (it_obj["primary_status"] if it_obj else m.get("status", "")),
                    "monday_url": f"https://amr-srl.monday.com/boards/{bid}/pulses/{iid}" if iid else f"https://amr-srl.monday.com/boards/{bid}",
                })
        base_resp["matched_items"] = matched
        return base_resp

    if intent == "clarify":
        cands = []
        for c in raw_plan.get("candidates") or []:
            bid = str(c.get("board_id", ""))
            if bid in allowed_ids:
                cands.append({
                    "board_id": bid,
                    "board_name": NEW_BOARDS_CATALOG[bid]["name"],
                    "item_id": str(c.get("item_id", "")),
                    "name": c.get("name", ""),
                    "commessa": c.get("commessa", ""),
                })
        base_resp["candidates"] = cands
        return base_resp

    # Validazione deterministica di ogni azione (update / create)
    validated_actions = []
    warnings = []
    change_counter = 0

    for act in raw_plan.get("actions") or []:
        bid = str(act.get("board_id", "")).strip()
        ok_acc, acc_err = can_access_new_board(user, bid)
        if not ok_acc:
            warnings.append(acc_err)
            continue

        sc = schemas.get(bid)
        if not sc:
            warnings.append(f"Schema non disponibile per board {bid}")
            continue

        atype = act.get("action_type") or ("create" if intent == "create" else "update")
        item_id = str(act.get("item_id") or "").strip()
        existing_it = all_items_by_id.get(f"{bid}:{item_id}") if (atype == "update" and item_id) else None

        if atype == "update" and not existing_it:
            warnings.append(f"Commessa #{item_id} non trovata su {sc['name']}")
            continue

        item_name = (existing_it["name"] if existing_it else (act.get("item_name") or "").strip())
        if atype == "create" and not item_name:
            warnings.append(f"Nome commessa mancante per creazione su {sc['name']}")
            continue

        validated_changes = []
        for ch in act.get("changes") or []:
            cid = str(ch.get("column_id") or "").strip()
            col_meta = sc["columns_by_id"].get(cid)
            if not col_meta:
                warnings.append(f"Colonna '{cid}' inesistente su {sc['name']}")
                continue
            ok_v, mon_val, disp_val, v_err = validate_and_format_column_value(col_meta, ch.get("value"), workspace_users)
            if not ok_v:
                warnings.append(v_err)
                continue
            before_txt = ""
            if existing_it:
                before_txt = (existing_it["columns_by_id"].get(cid, {}).get("text") or "").strip()
            change_counter += 1
            validated_changes.append({
                "change_id": f"ch_{change_counter}",
                "column_id": cid,
                "column_title": col_meta["title"],
                "column_type": col_meta["type"],
                "before": before_txt or "—",
                "after": disp_val,
                "monday_value": mon_val,
            })

        move_gid = (act.get("move_to_group_id") or "").strip()
        move_gtitle = ""
        if move_gid:
            g_obj = sc["groups_by_id"].get(move_gid)
            if g_obj:
                move_gtitle = g_obj["title"]
            else:
                move_gid = ""

        rename_to = (act.get("rename_to") or "").strip() if atype == "update" else ""
        comment = (act.get("comment") or "").strip()

        if atype == "update" and not validated_changes and not move_gid and not rename_to and not comment:
            continue

        validated_actions.append({
            "action_type": atype,
            "board_id": bid,
            "board_name": sc["name"],
            "item_id": item_id,
            "item_name": item_name,
            "commessa": (existing_it["commessa"] if existing_it else ""),
            "current_group": (existing_it["group_title"] if existing_it else ""),
            "move_to_group_id": move_gid,
            "move_to_group_title": move_gtitle,
            "rename_to": rename_to,
            "changes": validated_changes,
            "comment": comment,
            "monday_url": (existing_it["monday_url"] if existing_it else f"https://amr-srl.monday.com/boards/{bid}"),
        })

    if not validated_actions:
        base_resp["intent"] = "clarify"
        base_resp["answer_it"] = (
            "Non ci sono modifiche valide da applicare. "
            + ("Dettagli: " + " | ".join(warnings) if warnings else "Prova a specificare meglio la commessa e il campo da aggiornare.")
        )
        base_resp["warnings"] = warnings
        return base_resp

    token = uuid.uuid4().hex
    plan_record = {
        "token": token,
        "created_at": time.time(),
        "user_pin": str(user.get("pin") or ""),
        "user_name": user.get("name") or "Utente",
        "spoken_text": spoken_text,
        "original_text": original_text,
        "actions": validated_actions,
    }
    with _pending_lock:
        # Pulizia token scaduti
        cutoff = time.time() - PENDING_TTL
        for k in [k for k, v in _pending_plans.items() if v["created_at"] < cutoff]:
            _pending_plans.pop(k, None)
        _pending_plans[token] = plan_record

    # Esponi al frontend le azioni pulite (senza monday_value interno)
    preview_actions = []
    for act in validated_actions:
        preview_actions.append({
            **{k: v for k, v in act.items() if k != "changes"},
            "changes": [{k: v for k, v in c.items() if k != "monday_value"} for c in act["changes"]],
        })

    base_resp["action_token"] = token
    base_resp["actions"] = preview_actions
    base_resp["warnings"] = warnings
    return base_resp


# ═══════════════════════════════════════════════════════════════════════════
# ESECUZIONE CONFERMATA 1-TAP SU MONDAY.COM
# ═══════════════════════════════════════════════════════════════════════════

def execute_confirmed_plan(action_token: str, user: dict, selected_change_ids: list[str] | None = None) -> dict:
    """Applica su Monday.com il piano precedentemente validato e confermato dall'utente."""
    with _pending_lock:
        plan = _pending_plans.get(action_token)
        if not plan:
            return {"ok": False, "error": "Anteprima scaduta o già eseguita. Ripeti il comando vocale."}
        if (time.time() - plan["created_at"]) > PENDING_TTL:
            _pending_plans.pop(action_token, None)
            return {"ok": False, "error": "Anteprima scaduta (>10 min). Ripeti il comando vocale."}
        if plan["user_pin"] != str(user.get("pin") or ""):
            return {"ok": False, "error": "Questo token appartiene a un altro utente."}
        _pending_plans.pop(action_token, None)

    selected_set = set(selected_change_ids) if selected_change_ids is not None else None
    executed = []
    errors = []

    for act in plan["actions"]:
        bid = act["board_id"]
        ok_acc, acc_err = can_access_new_board(user, bid)
        if not ok_acc:
            errors.append(acc_err)
            continue

        atype = act["action_type"]
        item_id = act["item_id"]
        chosen_changes = [
            c for c in act["changes"]
            if (selected_set is None or c["change_id"] in selected_set)
        ]

        col_payload = {c["column_id"]: c["monday_value"] for c in chosen_changes}
        if act.get("rename_to"):
            col_payload["name"] = act["rename_to"]

        applied_labels = [f"{c['column_title']} → {c['after']}" for c in chosen_changes]

        if atype == "create":
            gid = act.get("move_to_group_id") or ""
            if gid:
                mut = "mutation ($bid: ID!, $gid: String!, $name: String!, $val: JSON!) { create_item(board_id: $bid, group_id: $gid, item_name: $name, column_values: $val) { id name } }"
                vars_d = {"bid": bid, "gid": gid, "name": act["item_name"], "val": json.dumps(col_payload)}
            else:
                mut = "mutation ($bid: ID!, $name: String!, $val: JSON!) { create_item(board_id: $bid, item_name: $name, column_values: $val) { id name } }"
                vars_d = {"bid": bid, "name": act["item_name"], "val": json.dumps(col_payload)}
            res = monday_query(mut, vars_d)
            created = (res.get("data") or {}).get("create_item") or {}
            new_id = str(created.get("id") or "")
            if not new_id:
                errors.append(f"Creazione fallita su {act['board_name']}: {res.get('errors')}")
                continue
            item_id = new_id
            applied_labels.insert(0, f"Creata commessa '{act['item_name']}' (#{new_id})")
        else:
            if col_payload:
                mut = f"mutation ($val: JSON!) {{ change_multiple_column_values(board_id: {bid}, item_id: {item_id}, column_values: $val, create_labels_if_missing: true) {{ id }} }}"
                res = monday_query(mut, {"val": json.dumps(col_payload)})
                if not (res.get("data") or {}).get("change_multiple_column_values"):
                    errors.append(f"Errore aggiornamento colonne su {act['board_name']} #{item_id}: {res.get('errors')}")
                    continue
                if act.get("rename_to"):
                    applied_labels.append(f"Rinominato → {act['rename_to']}")

            if act.get("move_to_group_id"):
                res_m = monday_query(
                    "mutation ($iid: ID!, $gid: String!) { move_item_to_group(item_id: $iid, group_id: $gid) { id } }",
                    {"iid": item_id, "gid": act["move_to_group_id"]},
                )
                if (res_m.get("data") or {}).get("move_item_to_group"):
                    applied_labels.append(f"Spostata in gruppo '{act['move_to_group_title']}'")

        if act.get("comment") and item_id:
            body = f"🎙️ <b>[Cockpit Vocale — {user.get('name', 'Operatore')}]</b> {act['comment']}"
            monday_query(
                "mutation ($iid: ID!, $body: String!) { create_update(item_id: $iid, body: $body) { id } }",
                {"iid": item_id, "body": body},
            )
            applied_labels.append("Nota aggiunta")

        invalidate_board_cache(bid)
        executed.append({
            "action_type": atype,
            "board_id": bid,
            "board_name": act["board_name"],
            "item_id": item_id,
            "item_name": act.get("rename_to") or act["item_name"],
            "applied": applied_labels,
            "monday_url": f"https://amr-srl.monday.com/boards/{bid}/pulses/{item_id}",
        })

    return {
        "ok": bool(executed) and not errors,
        "partial": bool(executed) and bool(errors),
        "executed": executed,
        "errors": errors,
        "message": (
            f"Aggiornamento completato su Monday ({len(executed)} {'scheda' if len(executed) == 1 else 'schede'})."
            if executed else "Nessuna modifica applicata."
        ),
    }


# ═══════════════════════════════════════════════════════════════════════════
# GESTIONE COMPITI PERSONALI, ORGANIZZAZIONE SQUADRA E TEMPI DI LAVORO
# ═══════════════════════════════════════════════════════════════════════════

def parse_duration_to_minutes(text: str | int | float | None) -> int:
    """Converte una durata testuale ('2h 30m', '45m', '1.5h', '2:15', '90') in minuti interi."""
    if text is None:
        return 0
    if isinstance(text, (int, float)):
        return max(0, int(round(text)))
    s = str(text).strip().lower()
    if not s:
        return 0
    # Formato H:MM
    m_col = re.match(r"^(\d{1,2}):(\d{1,2})$", s)
    if m_col:
        return int(m_col.group(1)) * 60 + int(m_col.group(2))
    total = 0
    matched = False
    m_h = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:h|ore|ora)\b", s)
    if m_h:
        total += int(round(float(m_h.group(1).replace(",", ".")) * 60))
        matched = True
    m_m = re.search(r"(\d+)\s*(?:m|min|minuti|minuto)\b", s)
    if m_m:
        total += int(m_m.group(1))
        matched = True
    if matched:
        return max(0, total)
    # Numero semplice: se <= 12 trattalo come ore solo se contiene punto/virgola, altrimenti minuti
    m_num = re.search(r"(\d+(?:[.,]\d+)?)", s)
    if m_num:
        val = float(m_num.group(1).replace(",", "."))
        if "." in m_num.group(1) or "," in m_num.group(1):
            return max(0, int(round(val * 60)))
        return max(0, int(round(val)))
    return 0


def format_minutes_human(total_minutes: int) -> str:
    """Formatta minuti interi in stringa pulita: '2h 30m', '1h', '45m'."""
    mins = max(0, int(total_minutes))
    if mins == 0:
        return "0m"
    h, m = divmod(mins, 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


def _resolve_team_member(token: str) -> dict | None:
    t = str(token or "").strip().lower()
    if not t:
        return None
    for m in TEAM_DIRECTORY:
        if t == m["label"].lower() or t == m["name"].lower() or any(a == t for a in m["aliases"]):
            return m
    for m in TEAM_DIRECTORY:
        if t in m["label"].lower() or t in m["name"].lower() or any(a in t for a in m["aliases"]):
            return m
    return None


def _is_item_completed(status_text: str) -> bool:
    low = (status_text or "").strip().lower()
    return low in ("fatto", "archiviato", "consegnato", "approvato", "imballato", "esecutivo ok", "pagata")


def _extract_item_assignees(it: dict, wcfg: dict) -> list[str]:
    """Estrae l'elenco dei nomi assegnati dalla colonna dropdown + eventuali colonne people native."""
    cols = it.get("columns_by_id") or {}
    found: list[str] = []
    seen_low = set()

    # 1. Colonna dropdown nativa 'Operatori Assegnati'
    dd_txt = (cols.get(wcfg["assignees_col"], {}).get("text") or "").strip()
    if dd_txt:
        for part in [x.strip() for x in dd_txt.split(",") if x.strip()]:
            m = _resolve_team_member(part)
            lbl = m["label"] if m else part
            if lbl.lower() not in seen_low:
                seen_low.add(lbl.lower())
                found.append(lbl)

    # 2. Colonne people native delle fasi
    for ph in wcfg["phases"]:
        pcol = ph.get("people_col")
        if pcol and pcol in cols:
            ptxt = (cols[pcol].get("text") or "").strip()
            if ptxt:
                for part in [x.strip() for x in ptxt.split(",") if x.strip()]:
                    m = _resolve_team_member(part)
                    lbl = m["label"] if m else part
                    if lbl.lower() not in seen_low:
                        seen_low.add(lbl.lower())
                        found.append(lbl)
    return found


def _build_task_card(it: dict, wcfg: dict) -> dict:
    cols = it.get("columns_by_id") or {}
    assignees = _extract_item_assignees(it, wcfg)
    instructions = (cols.get(wcfg["instructions_col"], {}).get("text") or "").strip()
    time_total_txt = (cols.get(wcfg["time_total_col"], {}).get("text") or "").strip()
    priority = (cols.get(wcfg["priority_col"], {}).get("text") or "").strip() if wcfg.get("priority_col") else ""
    timeline = (cols.get(wcfg["timeline_col"], {}).get("text") or "").strip() if wcfg.get("timeline_col") else ""

    phases_out = []
    phase_mins_sum = 0
    for ph in wcfg["phases"]:
        st = (cols.get(ph["status_col"], {}).get("text") or "").strip()
        tm = (cols.get(ph["time_col"], {}).get("text") or "").strip() if ph.get("time_col") else ""
        if ph.get("time_col") and ph["time_col"] != wcfg["time_total_col"]:
            phase_mins_sum += parse_duration_to_minutes(tm)
        phases_out.append({
            "id": ph["id"],
            "label": ph["label"],
            "status_col": ph["status_col"],
            "time_col": ph["time_col"],
            "status": st or "Da iniziare",
            "time": tm,
            "start_label": ph["start_label"],
            "done_label": ph["done_label"],
            "blocked_label": ph["blocked_label"],
        })

    total_mins = parse_duration_to_minutes(time_total_txt) or phase_mins_sum
    return {
        "board_id": it["board_id"],
        "board_name": wcfg["board_name"],
        "board_short": wcfg["short"],
        "item_id": it["id"],
        "name": it["name"],
        "commessa": it["commessa"],
        "group_title": it["group_title"],
        "primary_status": it["primary_status"] or "Da iniziare",
        "priority": priority,
        "due_date": it["due_date"],
        "timeline": timeline,
        "assignees": assignees,
        "instructions": instructions,
        "time_total": format_minutes_human(total_mins) if total_mins > 0 else "",
        "time_total_minutes": total_mins,
        "phases": phases_out,
        "is_completed": _is_item_completed(it["primary_status"]),
        "is_blocked": "bloccat" in (it["primary_status"] or "").lower() or "revision" in (it["primary_status"] or "").lower(),
        "monday_url": it["monday_url"],
    }


def _priority_sort_rank(priority: str) -> int:
    p = (priority or "").lower()
    if "urg" in p or "molto" in p or "crit" in p:
        return 0
    if "alta" in p:
        return 1
    if "media" in p or "norm" in p:
        return 2
    return 3


def get_my_tasks(user: dict, force: bool = False) -> dict:
    """Restituisce i compiti assegnati all'utente autenticato + le commesse aperte dei suoi reparti."""
    me = _resolve_team_member(user.get("name") or "")
    my_label = me["label"] if me else (user.get("name") or "")
    my_low = my_label.lower()

    allowed = get_allowed_board_ids(user)
    assigned_tasks = []
    department_open = []

    for bid in allowed:
        wcfg = BOARD_WORK_CONFIG.get(bid)
        if not wcfg:
            continue
        for it in get_board_items(bid, force=force):
            card = _build_task_card(it, wcfg)
            is_mine = any(a.lower() == my_low for a in card["assignees"])
            if is_mine:
                assigned_tasks.append(card)
            elif not card["is_completed"]:
                department_open.append(card)

    # Ordina: aperti prima (bloccati/urgenti/scadenza vicina), completati in fondo
    assigned_tasks.sort(key=lambda c: (
        c["is_completed"],
        not c["is_blocked"],
        _priority_sort_rank(c["priority"]),
        c["due_date"] or "9999-12-31",
    ))
    department_open.sort(key=lambda c: (
        _priority_sort_rank(c["priority"]),
        c["due_date"] or "9999-12-31",
    ))

    active_count = sum(1 for c in assigned_tasks if not c["is_completed"])
    total_my_mins = sum(c["time_total_minutes"] for c in assigned_tasks)

    return {
        "ok": True,
        "user_label": my_label,
        "can_organize": can_user_organize(user),
        "active_count": active_count,
        "completed_count": len(assigned_tasks) - active_count,
        "total_time_logged": format_minutes_human(total_my_mins) if total_my_mins > 0 else "0m",
        "my_tasks": assigned_tasks,
        "department_open": department_open[:40],
    }


def get_team_overview(organizer: dict, force: bool = False) -> dict:
    """Cabina di regia squadra (solo Maurizio, Gary, Massimo, Alessandro, Riccardo)."""
    if not can_user_organize(organizer):
        return {"ok": False, "error": "Accesso riservato a Maurizio Nordio e alla Direzione (Gary, Massimo, Alessandro)."}

    allowed = get_allowed_board_ids(organizer)
    member_tasks: dict[str, list[dict]] = {m["label"]: [] for m in TEAM_DIRECTORY}
    unassigned_open: list[dict] = []
    all_assignable_items: list[dict] = []

    for bid in allowed:
        wcfg = BOARD_WORK_CONFIG.get(bid)
        if not wcfg:
            continue
        for it in get_board_items(bid, force=force):
            card = _build_task_card(it, wcfg)
            all_assignable_items.append(card)
            if card["assignees"]:
                for a in card["assignees"]:
                    member_tasks.setdefault(a, []).append(card)
            elif not card["is_completed"]:
                unassigned_open.append(card)

    team_summary = []
    for m in TEAM_DIRECTORY:
        lbl = m["label"]
        tlist = member_tasks.get(lbl, [])
        tlist.sort(key=lambda c: (c["is_completed"], _priority_sort_rank(c["priority"]), c["due_date"] or "9999-12-31"))
        active = [c for c in tlist if not c["is_completed"]]
        blocked = [c for c in active if c["is_blocked"]]
        done = [c for c in tlist if c["is_completed"]]
        mins = sum(c["time_total_minutes"] for c in tlist)
        team_summary.append({
            "label": lbl,
            "name": m["name"],
            "department": m["department"],
            "active_count": len(active),
            "blocked_count": len(blocked),
            "completed_count": len(done),
            "total_time": format_minutes_human(mins) if mins > 0 else "0m",
            "tasks": tlist,
        })

    unassigned_open.sort(key=lambda c: (_priority_sort_rank(c["priority"]), c["due_date"] or "9999-12-31"))

    boards_cfg = [
        {
            "board_id": bid,
            "board_name": cfg["board_name"],
            "short": cfg["short"],
            "phases": [{"id": p["id"], "label": p["label"]} for p in cfg["phases"]],
        }
        for bid, cfg in BOARD_WORK_CONFIG.items()
        if bid in allowed
    ]

    return {
        "ok": True,
        "team": team_summary,
        "unassigned_open": unassigned_open[:60],
        "assignable_items": [c for c in all_assignable_items if not c["is_completed"]][:120],
        "boards_config": boards_cfg,
    }


def assign_team_task(
    organizer: dict,
    board_id: str,
    item_id: str,
    assignees: list[str],
    phase_id: str = "",
    instructions: str = "",
    priority: str = "",
    timeline_from: str = "",
    timeline_to: str = "",
    auto_start: bool = False,
) -> dict:
    """Assegna 1 o più operatori a una commessa/fase scrivendo nativamente su Monday."""
    if not can_user_organize(organizer):
        return {"ok": False, "error": "Solo Maurizio, Gary, Massimo e Alessandro possono assegnare compiti alla squadra."}
    bid = str(board_id).strip()
    iid = str(item_id).strip()
    ok_acc, acc_err = can_access_new_board(organizer, bid)
    if not ok_acc:
        return {"ok": False, "error": acc_err}

    wcfg = BOARD_WORK_CONFIG.get(bid)
    if not wcfg:
        return {"ok": False, "error": "Questa scheda non supporta l'assegnazione operativa squadra."}

    resolved_members = []
    for raw_a in (assignees or []):
        m = _resolve_team_member(raw_a)
        if m and m not in resolved_members:
            resolved_members.append(m)
    if not resolved_members:
        return {"ok": False, "error": "Seleziona almeno un operatore valido della squadra."}

    phase = next((p for p in wcfg["phases"] if p["id"] == phase_id), wcfg["phases"][0])
    labels_to_set = [m["label"] for m in resolved_members]
    col_vals: dict = {
        wcfg["assignees_col"]: {"labels": labels_to_set},
    }

    # Aggiorna istruzioni squadra (con fase + firma organizer)
    org_name = organizer.get("name") or "Direzione"
    if instructions and instructions.strip():
        stamp = datetime.datetime.now(TZ_ROME).strftime("%d/%m %H:%M")
        col_vals[wcfg["instructions_col"]] = {
            "text": f"[{phase['label']}] {instructions.strip()} — ({org_name}, {stamp})"
        }

    # Se la fase ha una colonna people nativa e ci sono monday_id, popola anche quella
    monday_ids = [int(m["monday_id"]) for m in resolved_members if m.get("monday_id")]
    if phase.get("people_col") and monday_ids:
        col_vals[phase["people_col"]] = {
            "personsAndTeams": [{"id": uid, "kind": "person"} for uid in monday_ids]
        }

    # Priorità opzionale
    if priority and wcfg.get("priority_col"):
        schemas = get_board_schemas()
        pmeta = (schemas.get(bid) or {}).get("columns_by_id", {}).get(wcfg["priority_col"])
        if pmeta:
            matched_p = _best_label_match(priority, pmeta.get("options", []))
            if matched_p:
                col_vals[wcfg["priority_col"]] = {"label": matched_p}

    # Timeline Giorni di Produzione opzionale
    if timeline_from and timeline_to and wcfg.get("timeline_col"):
        col_vals[wcfg["timeline_col"]] = {"from": timeline_from[:10], "to": timeline_to[:10]}

    # Avvia subito fase se richiesto
    if auto_start and phase.get("start_label"):
        col_vals[phase["status_col"]] = {"label": phase["start_label"]}

    res = monday_query(
        f"mutation ($val: JSON!) {{ change_multiple_column_values(board_id: {bid}, item_id: {iid}, column_values: $val, create_labels_if_missing: true) {{ id name }} }}",
        {"val": json.dumps(col_vals)},
    )
    updated = (res.get("data") or {}).get("change_multiple_column_values")
    if not updated:
        return {"ok": False, "error": f"Errore aggiornamento Monday: {res.get('errors')}"}

    note_suffix = f" | Istruzioni: {instructions.strip()}" if instructions and instructions.strip() else ""
    body = f"👥 <b>[Assegnazione Squadra — {org_name}]</b> Fase: <b>{phase['label']}</b> ➔ Assegnato a <b>{', '.join(labels_to_set)}</b>.{note_suffix}"
    monday_query(
        "mutation ($iid: ID!, $body: String!) { create_update(item_id: $iid, body: $body) { id } }",
        {"iid": iid, "body": body},
    )

    invalidate_board_cache(bid)
    return {
        "ok": True,
        "board_id": bid,
        "item_id": iid,
        "item_name": updated.get("name") or "",
        "assignees": labels_to_set,
        "phase": phase["label"],
        "message": f"Assegnato '{phase['label']}' a {', '.join(labels_to_set)} su {wcfg['board_name']}.",
    }


def log_work_time(
    user: dict,
    board_id: str,
    item_id: str,
    minutes: int,
    phase_id: str = "",
    note: str = "",
) -> dict:
    """
    Registra i tempi di lavoro del dipendente su una commessa:
    - Somma i minuti nella colonna tempo della fase scelta (es. Tempo Pantografo, Tempo Colore, ...)
    - Somma i minuti nel totale 'Tempo Lavorato' della scheda
    - Esegue rollup automatico su 'Tempo Lavorato' di GESTIONE PROGETTI NEW (2136092569)
    - Registra commento tracciato con nome dipendente, fase, data e durata.
    """
    bid = str(board_id).strip()
    iid = str(item_id).strip()
    ok_acc, acc_err = can_access_new_board(user, bid)
    if not ok_acc:
        return {"ok": False, "error": acc_err}

    wcfg = BOARD_WORK_CONFIG.get(bid)
    if not wcfg:
        return {"ok": False, "error": "Scheda non abilitata al tracciamento tempi."}

    try:
        mins = int(minutes)
    except Exception:
        mins = 0
    if mins <= 0 or mins > 960:
        return {"ok": False, "error": "Inserisci una durata valida compresa tra 1 minuto e 16 ore."}

    # Leggi item live per evitare sovrascritture concorrenti
    q = f'query {{ items(ids: ["{iid}"]) {{ id name column_values {{ id text }} }} }}'
    items = (monday_query(q).get("data") or {}).get("items") or []
    if not items:
        return {"ok": False, "error": f"Commessa #{iid} non trovata."}

    it = items[0]
    cols = {c["id"]: (c.get("text") or "").strip() for c in it.get("column_values", [])}
    meta = NEW_BOARDS_CATALOG[bid]
    commessa_code = cols.get(meta["commessa_col"], "")
    item_name = (it.get("name") or "").strip()

    phase = next((p for p in wcfg["phases"] if p["id"] == phase_id), wcfg["phases"][0])
    phase_time_col = phase.get("time_col") or wcfg["time_total_col"]
    board_total_col = wcfg["time_total_col"]

    col_vals: dict = {}
    prev_phase_m = parse_duration_to_minutes(cols.get(phase_time_col, ""))
    new_phase_m = prev_phase_m + mins
    new_phase_str = format_minutes_human(new_phase_m)
    col_vals[phase_time_col] = new_phase_str

    if board_total_col != phase_time_col:
        prev_board_m = parse_duration_to_minutes(cols.get(board_total_col, ""))
        new_board_m = prev_board_m + mins
        new_board_str = format_minutes_human(new_board_m)
        col_vals[board_total_col] = new_board_str
    else:
        new_board_str = new_phase_str

    res = monday_query(
        f"mutation ($val: JSON!) {{ change_multiple_column_values(board_id: {bid}, item_id: {iid}, column_values: $val) {{ id }} }}",
        {"val": json.dumps(col_vals)},
    )
    if not (res.get("data") or {}).get("change_multiple_column_values"):
        return {"ok": False, "error": f"Errore salvataggio tempo su Monday: {res.get('errors')}"}

    # Commento tracciato con operatore, fase e totale
    uname = user.get("name") or "Operatore"
    delta_str = format_minutes_human(mins)
    note_txt = f" — Nota: {note.strip()}" if note and note.strip() else ""
    body = (
        f"⏱️ <b>[Tempo Lavoro — {uname}]</b> Registrati <b>+{delta_str}</b> su <b>{phase['label']}</b> "
        f"(totale fase: <b>{new_phase_str}</b> | totale scheda: <b>{new_board_str}</b>){note_txt}"
    )
    monday_query(
        "mutation ($iid: ID!, $body: String!) { create_update(item_id: $iid, body: $body) { id } }",
        {"iid": iid, "body": body},
    )

    # Rollup automatico del tempo totale su GESTIONE PROGETTI NEW (2136092569)
    gp_total_str = ""
    if bid != "2136092569":
        try:
            gp_items = get_board_items("2136092569")
            gp_match = None
            if commessa_code:
                gp_match = next((x for x in gp_items if (x.get("commessa") or "").lower() == commessa_code.lower()), None)
            if not gp_match and item_name:
                gp_match = next((x for x in gp_items if (x.get("name") or "").lower() == item_name.lower()), None)
            if gp_match:
                gp_id = gp_match["id"]
                gp_prev_txt = (gp_match["columns_by_id"].get("text_mma3v7cn", {}).get("text") or "").strip()
                gp_new_str = format_minutes_human(parse_duration_to_minutes(gp_prev_txt) + mins)
                monday_query(
                    f"mutation ($val: JSON!) {{ change_multiple_column_values(board_id: 2136092569, item_id: {gp_id}, column_values: $val) {{ id }} }}",
                    {"val": json.dumps({"text_mma3v7cn": gp_new_str})},
                )
                invalidate_board_cache("2136092569")
                gp_total_str = gp_new_str
        except Exception as e:
            logger.warning("Rollup tempo su GP NEW fallito: %s", e)

    invalidate_board_cache(bid)
    return {
        "ok": True,
        "board_id": bid,
        "item_id": iid,
        "item_name": item_name,
        "phase": phase["label"],
        "added": delta_str,
        "phase_total": new_phase_str,
        "board_total": new_board_str,
        "gp_total": gp_total_str,
        "message": f"Registrati +{delta_str} su '{phase['label']}' (totale: {new_phase_str}).",
    }


def quick_task_status(
    user: dict,
    board_id: str,
    item_id: str,
    phase_id: str,
    action: str,
    note: str = "",
) -> dict:
    """Aggiornamento rapido 1-tap stato fase (start / done / blocked) dalla dashboard 'I Miei Compiti'."""
    bid = str(board_id).strip()
    iid = str(item_id).strip()
    ok_acc, acc_err = can_access_new_board(user, bid)
    if not ok_acc:
        return {"ok": False, "error": acc_err}

    wcfg = BOARD_WORK_CONFIG.get(bid)
    if not wcfg:
        return {"ok": False, "error": "Scheda non supportata."}

    phase = next((p for p in wcfg["phases"] if p["id"] == phase_id), wcfg["phases"][0])
    act_map = {
        "start": phase["start_label"],
        "done": phase["done_label"],
        "blocked": phase["blocked_label"],
    }
    target_label = act_map.get((action or "").lower())
    if not target_label:
        return {"ok": False, "error": "Azione stato non valida (start/done/blocked)."}

    res = monday_query(
        f'mutation {{ change_simple_column_value(board_id: {bid}, item_id: {iid}, column_id: "{phase["status_col"]}", value: "{target_label}") {{ id name }} }}'
    )
    upd = (res.get("data") or {}).get("change_simple_column_value")
    if not upd:
        return {"ok": False, "error": f"Errore aggiornamento stato su Monday: {res.get('errors')}"}

    uname = user.get("name") or "Operatore"
    if note and note.strip():
        icon = "⚠️" if action == "blocked" else ("✅" if action == "done" else "▶️")
        monday_query(
            "mutation ($iid: ID!, $body: String!) { create_update(item_id: $iid, body: $body) { id } }",
            {"iid": iid, "body": f"{icon} <b>[{uname} — {phase['label']} ➔ {target_label}]</b> {note.strip()}"},
        )

    invalidate_board_cache(bid)
    return {
        "ok": True,
        "board_id": bid,
        "item_id": iid,
        "phase": phase["label"],
        "new_status": target_label,
        "message": f"{phase['label']} aggiornato a '{target_label}'.",
    }


def get_today_hub(user: dict, force: bool = False) -> dict:
    """
    Restituisce in un'unica chiamata veloce tutto ciò che serve alla schermata principale 'Oggi — AMR OS':
    - compiti (per l'utente o filtrabili per membro squadra se Organizer)
    - scadenze e consegne imminenti (stile Agenda)
    - commesse che richiedono attenzione (bloccate, da assegnare, pronte CQ, in corso)
    - albero rapido commesse attive per la sidebar sinistra
    - elenco team & configurazione fasi per assegnazione/registrazione ore al volo
    """
    can_org = can_user_organize(user)
    me = _resolve_team_member(user.get("name") or "")
    my_label = me["label"] if me else (user.get("name") or "")
    my_low = my_label.lower()

    allowed = get_allowed_board_ids(user)
    all_cards: list[dict] = []
    deadlines: list[dict] = []
    sidebar_projects_map: dict[str, dict] = {}
    today_iso = datetime.datetime.now(TZ_ROME).date().isoformat()
    tomorrow_iso = (datetime.datetime.now(TZ_ROME).date() + datetime.timedelta(days=1)).isoformat()

    for bid in allowed:
        wcfg = BOARD_WORK_CONFIG.get(bid)
        if not wcfg:
            continue
        for it in get_board_items(bid, force=force):
            card = _build_task_card(it, wcfg)
            all_cards.append(card)

            # Albero commesse attive per sidebar (raggruppato per commessa o nome)
            if not card["is_completed"]:
                key = (card["commessa"] or card["name"]).lower()
                sp = sidebar_projects_map.get(key)
                if not sp:
                    sidebar_projects_map[key] = {
                        "key": key,
                        "name": card["name"],
                        "commessa": card["commessa"],
                        "board_id": card["board_id"],
                        "item_id": card["item_id"],
                        "due_date": card["due_date"],
                        "boards_total": 1,
                        "boards_done": 1 if card["is_completed"] else 0,
                        "is_blocked": card["is_blocked"],
                        "time_mins": card["time_total_minutes"],
                    }
                else:
                    sp["boards_total"] += 1
                    if card["is_completed"]:
                        sp["boards_done"] += 1
                    sp["is_blocked"] = sp["is_blocked"] or card["is_blocked"]
                    sp["time_mins"] += card["time_total_minutes"]
                    if card["due_date"] and (not sp["due_date"] or card["due_date"] < sp["due_date"]):
                        sp["due_date"] = card["due_date"]

            # Scadenze & Consegne imminenti (solo non completate con data consegna)
            if card["due_date"] and not card["is_completed"]:
                d_str = card["due_date"][:10]
                if d_str == today_iso:
                    day_badge = "OGGI"
                    urgency = "today"
                elif d_str == tomorrow_iso:
                    day_badge = "DOMANI"
                    urgency = "soon"
                elif d_str < today_iso:
                    day_badge = f"SCAD {d_str[8:10]}/{d_str[5:7]}"
                    urgency = "overdue"
                else:
                    day_badge = f"{d_str[8:10]}/{d_str[5:7]}"
                    urgency = "upcoming"
                deadlines.append({
                    "date": d_str,
                    "day_badge": day_badge,
                    "urgency": urgency,
                    "board_id": card["board_id"],
                    "board_short": card["board_short"],
                    "item_id": card["item_id"],
                    "name": card["name"],
                    "commessa": card["commessa"],
                    "status": card["primary_status"],
                    "assignees": card["assignees"],
                })

    # Deduplica scadenze per (commessa/nome, date) privilegiando la scheda più a valle
    dedup_deadlines = {}
    for dl in deadlines:
        k = ((dl["commessa"] or dl["name"]).lower(), dl["date"])
        dedup_deadlines[k] = dl
    deadlines_sorted = sorted(dedup_deadlines.values(), key=lambda x: x["date"])[:18]

    # Filtra compiti: per Organizer tutti gli aperti (filtrabili in UI per persona), per operatore i suoi + aperti del reparto
    open_cards = [c for c in all_cards if not c["is_completed"]]
    open_cards.sort(key=lambda c: (
        not c["is_blocked"],
        _priority_sort_rank(c["priority"]),
        c["due_date"] or "9999-12-31",
    ))

    my_open = [c for c in open_cards if any(a.lower() == my_low for a in c["assignees"])]
    my_done = [c for c in all_cards if c["is_completed"] and any(a.lower() == my_low for a in c["assignees"])]
    unassigned_open = [c for c in open_cards if not c["assignees"]]
    blocked_or_cq = [c for c in open_cards if c["is_blocked"] or c["board_id"] in ("5110293635", "5110293640")]

    sidebar_projects = sorted(
        sidebar_projects_map.values(),
        key=lambda x: (not x["is_blocked"], x["due_date"] or "9999-12-31", x["name"].lower()),
    )[:18]

    boards_cfg = [
        {
            "board_id": bid,
            "board_name": cfg["board_name"],
            "short": cfg["short"],
            "phases": [{"id": p["id"], "label": p["label"]} for p in cfg["phases"]],
        }
        for bid, cfg in BOARD_WORK_CONFIG.items()
        if bid in allowed
    ]

    return {
        "ok": True,
        "user_label": my_label,
        "can_organize": can_org,
        "today_iso": today_iso,
        "my_open_count": len(my_open),
        "total_open_count": len(open_cards),
        "my_tasks": my_open + my_done[:10],
        "all_open_tasks": open_cards[:80] if can_org else (my_open + [c for c in open_cards if c not in my_open][:30]),
        "unassigned_open": unassigned_open[:40],
        "attention_items": (blocked_or_cq + [c for c in unassigned_open if c not in blocked_or_cq] + open_cards)[:35],
        "deadlines": deadlines_sorted,
        "sidebar_projects": sidebar_projects,
        "team_directory": [{"label": m["label"], "name": m["name"], "department": m["department"]} for m in TEAM_DIRECTORY],
        "boards_config": boards_cfg,
    }
