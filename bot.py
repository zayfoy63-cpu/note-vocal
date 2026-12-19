import os
import json
import re
import tempfile
import threading
import time
import io
import traceback
import asyncio
import difflib
import unicodedata
import urllib.request
import urllib.parse
import urllib.error


import numpy as np
from flask import Flask, jsonify, send_from_directory, make_response, request
from google import genai
from google.genai import types
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, filters, ContextTypes,
)
import gspread
from google.oauth2.service_account import Credentials
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.units import cm

# ── Config ────────────────────────────────────────────────────────────────────
client_gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
flask_app = Flask(__name__, static_folder=".")

# Modèle Gemini unique pour tout le bot. Variable d'env GEMINI_MODEL = choix forcé ;
# sinon le premier candidat qui répond OK est retenu au démarrage (voir _resoudre_modele_gemini).
GEMINI_CANDIDATS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or GEMINI_CANDIDATS[-1]
_modele_force = bool(os.environ.get("GEMINI_MODEL", "").strip())
_modele_resolu = _modele_force
_modele_lock = threading.Lock()

def _decrire_erreur_gemini(e: Exception) -> str:
    """Message complet : code HTTP, statut et message de l'API (ClientError/ServerError), + indice lisible."""
    code = getattr(e, "code", None)
    status = getattr(e, "status", None)
    msg = getattr(e, "message", None) or str(e)
    out = f"{type(e).__name__} code={code} status={status} message={msg}"
    if code == 429 or status == "RESOURCE_EXHAUSTED":
        out = "quota épuisé (429) — " + out
    elif code == 403 or status == "PERMISSION_DENIED":
        out = "clé API invalide ou non autorisée (403) — " + out
    elif code == 404 or status == "NOT_FOUND":
        out = f"modèle introuvable (404) — " + out
    elif code == 401 or (code == 400 and "API key" in str(msg)):
        out = "clé API invalide (" + str(code) + ") — " + out
    return out

def _tester_modele(modele: str) -> str:
    """Appel minimal sur un modèle. Retourne 'OK' ou le message d'erreur complet."""
    try:
        client_gemini.models.generate_content(
            model=modele, contents="Réponds OK.",
            config=types.GenerateContentConfig(max_output_tokens=16))
        return "OK"
    except Exception as e:
        return _decrire_erreur_gemini(e)

def _resoudre_modele_gemini() -> str:
    """Si GEMINI_MODEL n'est pas imposé : teste les candidats dans l'ordre et garde le premier OK."""
    global GEMINI_MODEL, _modele_resolu
    with _modele_lock:
        if _modele_resolu:
            return GEMINI_MODEL
        for m in GEMINI_CANDIDATS:
            res = _tester_modele(m)
            print(f"🔎 Gemini {m} : {res}")
            if res == "OK":
                GEMINI_MODEL = m
                _modele_resolu = True
                break
        else:
            print(f"❌ Aucun modèle Gemini candidat ne répond ; conservé : {GEMINI_MODEL}")
        return GEMINI_MODEL

ATTENTE_CORRECTION = 1
COLONNES = ["Thème", "Source", "Référence", "Donnée", "Explication", "Traduction FR", "Lien", "Notes liées"]
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
THEMES_PRINCIPAUX = [
    "Philosophie", "Religion", "Psychologie", "Économie", "Finance",
    "Histoire", "Sciences", "Développement personnel", "Politique", "Référence"
]
def _env_int(nom: str, defaut: int, mini: int = 1) -> int:
    try:
        return max(mini, int(os.environ.get(nom, defaut)))
    except (TypeError, ValueError):
        return defaut

# Regroupement des sous-thèmes (surchargeables par variables d'environnement, sans toucher au code)
GROUPES_MAX = _env_int("GROUPES_MAX", 15)                       # nombre maximum de groupes pour toute la base
MIN_NOTES_PAR_GROUPE = _env_int("MIN_NOTES_PAR_GROUPE", 3)      # taille minimale visée d'un groupe (en notes)
notes_en_attente = {}

# ── Google Sheets ─────────────────────────────────────────────────────────────

def get_sheet():
    creds_dict = json.loads(os.environ["GOOGLE_CREDENTIALS"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(os.environ["SPREADSHEET_ID"]).sheet1

def init_sheet(sheet):
    row1 = sheet.row_values(1)
    if not row1:
        sheet.append_row(COLONNES)
    elif "Notes liées" not in row1:
        sheet.update_cell(1, len(row1) + 1, "Notes liées")

def save_to_sheet(note: dict):
    sheet = get_sheet()
    init_sheet(sheet)
    sheet.append_row([
        note.get("theme", ""), note.get("source", ""), note.get("reference", ""),
        note.get("donnee", ""), note.get("explication", ""),
        note.get("traduction_fr", ""), note.get("lien", ""), note.get("notes_liees", ""),
    ])

def get_all_notes() -> list:
    return get_sheet().get_all_records()

def update_row(row_index: int, note: dict):
    get_sheet().update(f"A{row_index}:H{row_index}", [[
        note.get("theme", ""), note.get("source", ""), note.get("reference", ""),
        note.get("donnee", ""), note.get("explication", ""),
        note.get("traduction_fr", ""), note.get("lien", ""), note.get("notes_liees", ""),
    ]])

def delete_row(row_index: int):
    get_sheet().delete_rows(row_index)

# ── Graphe de connaissance ────────────────────────────────────────────────────

GRAPH_SHEET_NAME = "Graphe"
GRAPH_COLONNES = ["Note_ID", "Sous_theme", "Concepts_cles", "Notes_liees", "Type_lien", "Raison_lien", "Detail", "Titre_court"]  # Sous_theme = groupe large, Detail = sous-thème fin, Titre_court = titre de 3 à 6 mots affiché sur la carte
GRAPH_BATCH = 40
graph_job = {"running": False, "done": 0, "total": 0, "error": None, "finished": False, "warnings": [], "phase": "", "fusions": 0, "groupes": 0,
             "titres": 0, "renommes": 0}
graph_lock = threading.Lock()

def _get_spreadsheet():
    creds_dict = json.loads(os.environ["GOOGLE_CREDENTIALS"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    return gspread.authorize(creds).open_by_key(os.environ["SPREADSHEET_ID"])

def _assurer_colonnes(ws, n: int):
    """Agrandit la feuille si elle a moins de n colonnes (sinon l'écriture des en-têtes dépasse la grille)."""
    if getattr(ws, "col_count", n) < n:
        ws.add_cols(n - ws.col_count)

def init_graph_sheet():
    """Crée la feuille 'Graphe' si absente (avec ses en-têtes) et la retourne."""
    ss = _get_spreadsheet()
    try:
        ws = ss.worksheet(GRAPH_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet(title=GRAPH_SHEET_NAME, rows=1000, cols=len(GRAPH_COLONNES))
    _assurer_colonnes(ws, len(GRAPH_COLONNES))
    if ws.row_values(1) != GRAPH_COLONNES:
        ws.update("A1:H1", [GRAPH_COLONNES])
    return ws

def get_graph_rows() -> list:
    return init_graph_sheet().get_all_records()

def _txt(v) -> str:
    """Valeur de cellule -> str. get_all_records() renvoie des int/float pour les cellules numériques."""
    return "" if v is None else str(v).strip()

def _cle_id(k) -> str:
    """'Note 2', 'note_2', '2.0', 2 -> '2'. Sinon la clé nettoyée telle quelle."""
    k = _txt(k)
    m = re.fullmatch(r"(?:note|id|n°|#)?[\s_:#-]*(\d+)(?:\.0+)?", k, flags=re.IGNORECASE)
    return m.group(1) if m else k

def _normaliser_mapping(brut) -> dict:
    """Réponse Gemini -> {str(note_id): str(sous_theme)}.
    Accepte {id: st}, {"sous_themes": {id: st}}, ou [{"id":..,"sous_theme":..}] ; clés "Note 2" -> "2" ; ignore les entrées invalides."""
    out = {}
    if isinstance(brut, dict):
        if len(brut) == 1:  # enveloppe {"sous_themes": {...}} ou {"result": [...]}
            unique = next(iter(brut.values()))
            if isinstance(unique, (dict, list)):
                return _normaliser_mapping(unique)
        for k, v in brut.items():
            if isinstance(v, str) and v.strip():
                out[_cle_id(k)] = v.strip()
    elif isinstance(brut, list):
        for item in brut:
            if not isinstance(item, dict):
                continue
            k = next((item[c] for c in ("id", "note_id", "Note_ID", "ID") if c in item), None)
            v = next((item[c] for c in ("sous_theme", "sous-theme", "Sous_theme", "sous_thème", "theme") if c in item), None)
            if k is not None and isinstance(v, str) and v.strip():
                out[_cle_id(k)] = v.strip()
    return out

def _parser_json_gemini(texte: str):
    texte = re.sub(r"^```(?:json)?|```$", "", texte.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(texte)
    except Exception:
        m = re.search(r"(\{.*\}|\[.*\])", texte, re.DOTALL)
        return json.loads(m.group()) if m else {}

def _resoudre_fusion(brut, existants: set) -> dict:
    """Valide la table {ancien: final} : uniquement des noms existants, chaînes résolues, identités ignorées."""
    if not isinstance(brut, dict):
        return {}
    table = {_txt(k): _txt(v) for k, v in brut.items()
             if isinstance(v, str) and _txt(k) in existants and _txt(v) in existants}
    final = {}
    for ancien in table:
        cible, vus = ancien, set()
        while cible in table and cible not in vus:  # A->B, B->C => A->C ; boucle = on s'arrête
            vus.add(cible)
            cible = table[cible]
        if cible != ancien and cible in existants:
            final[ancien] = cible
    return final

async def _fusionner_sous_themes(compte: dict) -> dict:
    """Passe de fusion des quasi-doublons sur la liste officielle {nom: nb_notes} (feuille Sous_themes).
    Un seul appel Gemini. Retourne la table appliquée {ancien: final} ({} si rien à fusionner ou en cas d'échec)."""
    compte = {n: c for n, c in compte.items() if n}
    if len(compte) < 2:
        return {}
    liste = [{"nom": n, "notes": c} for n, c in sorted(compte.items(), key=lambda x: (-x[1], x[0]))]
    prompt = (
        "Voici les sous-thèmes d'une base de notes, avec leur nombre de notes.\n"
        "Regroupe UNIQUEMENT les quasi-doublons (même sujet, formulation différente), par exemple "
        "« Jurisprudence rituelle » et « Jurisprudence islamique », ou « Inventions islamiques » et « Sciences islamiques ».\n"
        "RÈGLES :\n"
        "- Le nom final est le plus clair et le plus utilisé parmi les noms regroupés, et doit être l'un des noms de la liste.\n"
        "- Ne fusionne PAS des sujets réellement différents.\n"
        "- Réponds UNIQUEMENT avec un objet JSON {\"ancien_nom\": \"nom_final\"} contenant seulement les noms à renommer "
        "({} s'il n'y a rien à fusionner).\n\n"
        + json.dumps(liste, ensure_ascii=False)
    )
    print(f"🧩 fusion sous-thèmes : {len(compte)} distincts, prompt :\n{prompt[:500]}")
    modele = GEMINI_MODEL
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(client_gemini.models.generate_content, model=modele, contents=prompt),
            timeout=90,
        )
        brut_txt = response.text or ""
        print(f"🧩 fusion réponse brute :\n{brut_txt[:1500]}")
        brut = _parser_json_gemini(brut_txt) if "{" in brut_txt else None
        if not isinstance(brut, dict):
            raise ValueError("la réponse n'est pas un objet JSON")
        table = _resoudre_fusion(brut, set(compte))
    except Exception as e:
        detail = _decrire_erreur_gemini(e) if hasattr(e, "code") else f"{type(e).__name__}: {e}"
        print(f"⚠️ fusion sous-thèmes échouée, sous-thèmes conservés : {detail}\n{traceback.format_exc()}")
        with graph_lock:
            graph_job["warnings"].append(f"fusion des sous-thèmes : réponse Gemini invalide ou erreur ({detail[:300]}), sous-thèmes conservés")
        return {}
    print(f"🧩 table de fusion appliquée ({len(table)}) : {json.dumps(table, ensure_ascii=False)}")
    return table

SOUS_THEMES_SHEET_NAME = "Sous_themes"
SOUS_THEMES_COLONNES = ["Nom", "Theme_principal", "Nb_notes", "Niveau", "Parent"]

def init_sous_themes_sheet():
    """Crée la feuille 'Sous_themes' (groupes + détails) si absente, avec ses en-têtes, et la retourne."""
    ss = _get_spreadsheet()
    try:
        ws = ss.worksheet(SOUS_THEMES_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet(title=SOUS_THEMES_SHEET_NAME, rows=500, cols=len(SOUS_THEMES_COLONNES))
    _assurer_colonnes(ws, len(SOUS_THEMES_COLONNES))
    if ws.row_values(1) != SOUS_THEMES_COLONNES:
        ws.update("A1:E1", [SOUS_THEMES_COLONNES])
    return ws

def _cle_nom(nom: str) -> str:
    """Clé de comparaison : sans accents, casse, ponctuation ni espaces multiples."""
    n = unicodedata.normalize("NFKD", _txt(nom))
    n = "".join(c for c in n if not unicodedata.combining(c)).casefold()
    return re.sub(r"[\W_]+", " ", n).strip()

def _aligner_sur_officiel(nom: str, par_cle: dict) -> str:
    """Si `nom` ne diffère d'un nom officiel que par la casse/les accents/une lettre (pluriel...), renvoie le nom officiel."""
    k = _cle_nom(nom)
    if k in par_cle:
        return par_cle[k]
    for k2, orig in par_cle.items():
        if difflib.SequenceMatcher(None, k, k2).ratio() >= 0.9:
            return orig
    return nom

# ── Modèle de données du graphe ───────────────────────────────────────────────
# details : {note_id: détail fin}  (ex : "Médecine arabe")        -> colonne Graphe.Detail
# parent  : {détail: groupe large} (ex : "Sciences arabes")        -> colonne Graphe.Sous_theme
# Un détail absent de `parent` est « orphelin » (pas encore rattaché) : Sous_theme = détail en attendant.

def _theme_note(notes: list, nid: int) -> str:
    return (_txt(notes[nid - 2].get("Thème")) if 0 <= nid - 2 < len(notes) else "") or "Autre"

def _stats_details(details: dict, notes: list):
    """-> ({détail: nb_notes}, {détail: {thème: nb}})"""
    nb, th = {}, {}
    for nid, d in details.items():
        nb[d] = nb.get(d, 0) + 1
        t = th.setdefault(d, {})
        tn = _theme_note(notes, nid)
        t[tn] = t.get(tn, 0) + 1
    return nb, th

def _principal(compte: dict) -> str:
    return max(compte, key=lambda k: (compte[k], k)) if compte else "Autre"

def _lignes_sous_themes(details: dict, parent: dict, notes: list) -> list:
    """[[Nom, Theme_principal, Nb_notes, Niveau, Parent]] : d'abord les groupes, puis les détails (triés par groupe)."""
    nb, th = _stats_details(details, notes)
    g_nb, g_th = {}, {}
    for d, n in nb.items():
        g = parent.get(d)
        if not g:
            continue
        g_nb[g] = g_nb.get(g, 0) + n
        for t, c in th[d].items():
            g_th.setdefault(g, {})
            g_th[g][t] = g_th[g].get(t, 0) + c
    lignes = [[g, _principal(g_th[g]), c, "groupe", ""] for g, c in sorted(g_nb.items(), key=lambda x: (-x[1], x[0]))]
    for d in sorted(nb, key=lambda d: (parent.get(d) or "\uffff", -nb[d], d)):
        lignes.append([d, _principal(th[d]), nb[d], "detail", parent.get(d, "")])
    return lignes

def _ecrire_feuilles_graphe(ws, ws_st, details: dict, parent: dict, notes: list, existants: dict):
    """Réécrit Graphe (Sous_theme = groupe, Detail = sous-thème fin ; colonnes de liens et Titre_court conservées) et Sous_themes."""
    ids = set(details)
    for k, e in existants.items():  # une note avec un titre court mais sans classement garde sa ligne
        m = re.fullmatch(r"(\d+)(?:\.0+)?", _txt(k))
        if m and _txt(e.get("Titre_court")) and 2 <= int(m.group(1)) < len(notes) + 2:
            ids.add(int(m.group(1)))
    rows = []
    for nid in sorted(ids):
        d = details.get(nid, "")
        e = existants.get(str(nid), {})
        rows.append([nid, (parent.get(d) or d) if d else "", _txt(e.get("Concepts_cles")), _txt(e.get("Notes_liees")),
                     _txt(e.get("Type_lien")), _txt(e.get("Raison_lien")), d, _txt(e.get("Titre_court"))])
    ws.batch_clear(["A2:H"])
    if rows:
        ws.update(f"A2:H{len(rows) + 1}", rows)
    lignes = _lignes_sous_themes(details, parent, notes)
    ws_st.batch_clear(["A2:E"])
    if lignes:
        ws_st.update(f"A2:E{len(lignes) + 1}", lignes)

def _charger_classement(notes: list, lignes_graphe: list, lignes_officiel: list):
    """Relit l'état persistant. -> (details {nid: détail}, parent {détail: groupe}, noms de détails officiels).
    Ligne sans Detail = ancien format (Sous_theme = sous-thème fin, sans groupe). Sous-thème vide ou égal au thème = non classée."""
    groupes_off = {_txt(r.get("Nom")) for r in lignes_officiel
                   if _txt(r.get("Niveau")).lower() == "groupe" and _txt(r.get("Nom"))}
    details_off = [_txt(r.get("Nom")) for r in lignes_officiel
                   if _txt(r.get("Nom")) and _txt(r.get("Niveau")).lower() in ("", "detail", "détail")]
    details, votes = {}, {}
    for r in lignes_graphe:
        m = re.fullmatch(r"(\d+)(?:\.0+)?", _txt(r.get("Note_ID")))
        st, det = _txt(r.get("Sous_theme")), _txt(r.get("Detail"))
        if not m or not (st or det):
            continue
        nid = int(m.group(1))
        if not (2 <= nid < len(notes) + 2):  # note supprimée
            continue
        d = det or st
        if d.casefold() == _theme_note(notes, nid).casefold():  # ancien « secours » : à refaire
            continue
        details[nid] = d
        if det and st in groupes_off:
            votes.setdefault(det, {})
            votes[det][st] = votes[det].get(st, 0) + 1
    parent = {d: max(v, key=lambda g: (v[g], g)) for d, v in votes.items()}
    return details, parent, details_off

def _limiter_groupes(parent: dict, nb: dict, th: dict, maximum: int) -> int:
    """Garantit len(groupes) <= maximum : le plus petit groupe est absorbé par le plus gros groupe de même thème
    principal (sinon le plus gros). Retourne le nombre de groupes absorbés."""
    absorbes = 0
    def taille(g):
        return sum(nb.get(d, 0) for d, p in parent.items() if p == g)
    def theme(g):
        c = {}
        for d, p in parent.items():
            if p == g:
                for t, n in th.get(d, {}).items():
                    c[t] = c.get(t, 0) + n
        return _principal(c)
    while len(set(parent.values())) > maximum:
        groupes = sorted(set(parent.values()), key=lambda g: (taille(g), g))
        petit, autres = groupes[0], groupes[1:]
        meme = [g for g in autres if theme(g) == theme(petit)]
        cible = max(meme or autres, key=lambda g: (taille(g), g))
        for d, p in list(parent.items()):
            if p == petit:
                parent[d] = cible
        absorbes += 1
    return absorbes

async def _regrouper_details(details: dict, parent: dict, notes: list) -> dict:
    """Passe de regroupement : rattache les détails à des groupes larges (au plus GROUPES_MAX pour toute la base).
    - aucun groupe encore (première fois / ?force=1) : regroupement complet de tous les détails ;
    - sinon : seuls les détails orphelins (nouveaux) sont rattachés, en réutilisant d'abord les groupes existants.
    Un seul appel Gemini, et aucun s'il n'y a rien à rattacher. Retourne le nouveau `parent` (inchangé en cas d'échec)."""
    nb, th = _stats_details(details, notes)
    parent = {d: g for d, g in parent.items() if d in nb}
    orphelins = [d for d in nb if d not in parent]
    if not orphelins:
        return parent
    complet = not parent
    fiche = lambda d: {"detail": d, "notes": nb[d], "theme": _principal(th[d])}
    if complet:
        a_placer = sorted(nb, key=lambda d: (-nb[d], d))
        prompt = (
            "Voici les sous-thèmes détaillés (« détails ») d'une base de notes : nom, nombre de notes, thème principal.\n"
            f"Regroupe-les en groupes larges (nom court de 2 à 4 mots, en français), AU PLUS {GROUPES_MAX} groupes pour TOUTE la base "
            "(exemple : « Médecine arabe », « Astronomie arabe » et « Mathématiques arabes » -> « Sciences arabes »).\n"
            "RÈGLES :\n"
            f"- Chaque groupe doit réunir au moins {MIN_NOTES_PAR_GROUPE} notes (somme des notes de ses détails) quand c'est possible.\n"
            "- Rattache les détails à 1 seule note au groupe le plus proche. Ne crée pas de groupe de moins de 2 notes, "
            "sauf si le sujet est vraiment isolé.\n"
            "- Ne mélange pas des sujets sans rapport juste pour atteindre le minimum.\n"
            "- Les noms de groupes doivent être DISTINCTS : deux groupes ne commencent jamais par les mêmes mots "
            "(pas « Histoire et culture » et « Histoire et société »), chaque nom est précis et complet.\n"
            "- Chaque détail de la liste apparaît exactement une fois dans ta réponse.\n"
            "- Réponds UNIQUEMENT avec un objet JSON {\"détail\": \"groupe\"}.\n\n"
            + json.dumps([fiche(d) for d in a_placer], ensure_ascii=False)
        )
    else:
        a_placer = sorted(orphelins, key=lambda d: (-nb[d], d))
        groupes = {}
        for d, g in parent.items():
            groupes.setdefault(g, []).append(d)
        existants = {g: sorted(ds, key=lambda d: (-nb[d], d))[:12] for g, ds in groupes.items()}
        prompt = (
            "Une base de notes est organisée en GROUPES larges contenant des sous-thèmes détaillés (« détails »).\n"
            "Rattache chaque détail NOUVEAU de la liste « à placer » à un groupe.\n"
            "RÈGLES :\n"
            "- Réutilise EXACTEMENT un groupe existant dès qu'il convient.\n"
            f"- Ne crée un nouveau groupe (nom de 2 à 4 mots) que si AUCUN groupe existant ne convient. Il y a {len(groupes)} groupes "
            f"et le maximum pour toute la base est {GROUPES_MAX}. Ne crée JAMAIS un nom proche d'un groupe existant "
            "ni commençant par les mêmes mots qu'un autre groupe.\n"
            "- Réponds UNIQUEMENT avec un objet JSON {\"détail\": \"groupe\"} couvrant tous les détails à placer.\n\n"
            f"Groupes existants (avec quelques-uns de leurs détails) : {json.dumps(existants, ensure_ascii=False)}\n\n"
            f"À placer : {json.dumps([fiche(d) for d in a_placer], ensure_ascii=False)}"
        )
    mode = "complet" if complet else f"incrémental ({len(a_placer)} orphelin(s))"
    print(f"🧩 regroupement {mode} : {len(nb)} détails, prompt ({len(prompt)} car.) :\n{prompt[:500]}")
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(client_gemini.models.generate_content, model=GEMINI_MODEL, contents=prompt),
            timeout=120)
        brut_txt = response.text or ""
        print(f"🧩 regroupement réponse brute :\n{brut_txt[:1500]}")
        brut = _parser_json_gemini(brut_txt) if "{" in brut_txt else None
        if not isinstance(brut, dict):
            raise ValueError("la réponse n'est pas un objet JSON")
    except Exception as e:
        detail = _decrire_erreur_gemini(e) if hasattr(e, "code") else f"{type(e).__name__}: {e}"
        print(f"⚠️ regroupement échoué : {detail}\n{traceback.format_exc()}")
        with graph_lock:
            graph_job["warnings"].append(
                f"regroupement en groupes : réponse Gemini invalide ou erreur ({detail[:300]}), "
                f"{len(orphelins)} détails sans groupe (réessayé à la prochaine génération)")
        return parent

    cles = {_cle_nom(d): d for d in a_placer}
    propose = {}
    for k, v in brut.items():
        d = cles.get(_cle_nom(_txt(k)))
        if d and isinstance(v, str) and _txt(v):
            propose[d] = _txt(v)
    par_cle = {_cle_nom(g): g for g in set(parent.values())}
    nouveaux = set()
    nouveau = dict(parent)
    refus = 0
    for d in a_placer:
        g = propose.get(d)
        if not g:
            continue
        g = _aligner_sur_officiel(g, par_cle)
        if g not in set(nouveau.values()):
            if not complet and len(set(nouveau.values())) >= GROUPES_MAX:
                refus += 1  # plafond atteint : ce détail reste orphelin
                continue
            nouveaux.add(g)
            par_cle[_cle_nom(g)] = g
        nouveau[d] = g
    forces = _limiter_groupes(nouveau, nb, th, GROUPES_MAX)
    manquants = [d for d in a_placer if d not in nouveau]
    print(f"🧩 regroupement : {len(set(nouveau.values()))} groupes, {len(nouveaux)} nouveau(x), "
          f"{forces} absorbé(s) pour respecter GROUPES_MAX={GROUPES_MAX}, {len(manquants)} non placé(s)")
    with graph_lock:
        if forces:
            graph_job["warnings"].append(f"regroupement : {forces} petit(s) groupe(s) absorbé(s) pour respecter la limite de {GROUPES_MAX} groupes")
        if refus:
            graph_job["warnings"].append(f"regroupement : limite de {GROUPES_MAX} groupes atteinte, {refus} détail(s) non rattaché(s) (GROUPES_MAX est réglable)")
        if manquants and not refus:
            graph_job["warnings"].append(f"regroupement : {len(manquants)} détail(s) absents de la réponse Gemini, réessayés à la prochaine génération")
    return nouveau

def _mots_cle(nom: str) -> list:
    return _cle_nom(nom).split()

def _noms_proches(a: str, b: str) -> bool:
    """Deux noms de groupes trop proches : mêmes deux premiers mots, l'un commence l'autre, ou quasi identiques."""
    ma, mb = _mots_cle(a), _mots_cle(b)
    if not ma or not mb or ma == mb:
        return bool(ma) and ma == mb
    n = min(len(ma), len(mb))
    if ma[:n] == mb[:n]:                      # « Histoire et » / « Histoire et culture »
        return True
    if len(ma) >= 2 and len(mb) >= 2 and ma[:2] == mb[:2]:
        return True
    return difflib.SequenceMatcher(None, " ".join(ma), " ".join(mb)).ratio() >= 0.85

def _groupes_en_conflit(noms: list) -> list:
    """Groupes (listes de noms) reliés entre eux par une proximité de nom ; seuls ceux de taille >= 2."""
    comp = {n: n for n in noms}
    def racine(x):
        while comp[x] != x:
            comp[x] = comp[comp[x]]
            x = comp[x]
        return x
    for i, a in enumerate(noms):
        for b in noms[i + 1:]:
            if _noms_proches(a, b):
                comp[racine(a)] = racine(b)
    amas = {}
    for n in noms:
        amas.setdefault(racine(n), []).append(n)
    return [v for v in amas.values() if len(v) >= 2]

async def _distinguer_groupes(details: dict, parent: dict, notes: list):
    """Si deux groupes ont des noms trop proches, redemande à Gemini des noms plus précis pour ces seuls groupes.
    -> (parent mis à jour, nombre de groupes renommés). En cas d'échec, noms inchangés + avertissement."""
    noms = sorted(set(parent.values()))
    amas_liste = _groupes_en_conflit(noms)
    if not amas_liste:
        return parent, 0
    nb, _ = _stats_details(details, notes)
    contenu = {}
    for d, g in parent.items():
        contenu.setdefault(g, []).append(d)
    renommes = 0
    for amas in amas_liste:
        autres = [g for g in noms if g not in amas]
        courant = list(amas)
        nouveaux = {}
        for essai in range(2):
            fiches = {g: {"notes": sum(nb.get(d, 0) for d in contenu.get(g, [])),
                          "sous_themes": sorted(contenu.get(g, []), key=lambda d: -nb.get(d, 0))[:12]} for g in courant}
            prompt = (
                "Ces groupes d'une base de notes ont des noms trop proches (ils commencent par les mêmes mots ou se confondent).\n"
                "Donne à CHACUN un nom plus précis, en français, de 2 à 4 mots (30 caractères maximum), qui décrit ce qu'il contient vraiment.\n"
                "RÈGLES : les noms doivent être distincts, aucun ne doit commencer par les mêmes mots qu'un autre groupe "
                f"(y compris ceux-ci, déjà pris : {json.dumps(autres, ensure_ascii=False)}), pas de points de suspension.\n"
                "Réponds UNIQUEMENT avec un objet JSON {\"ancien nom\": \"nouveau nom\"} couvrant tous les groupes.\n\n"
                + json.dumps(fiches, ensure_ascii=False))
            print(f"🏷️ noms de groupes trop proches {courant} (essai {essai + 1})")
            try:
                response = await asyncio.wait_for(
                    asyncio.to_thread(client_gemini.models.generate_content, model=GEMINI_MODEL, contents=prompt), timeout=90)
                brut = _parser_json_gemini(response.text or "")
                if not isinstance(brut, dict):
                    raise ValueError("la réponse n'est pas un objet JSON")
            except Exception as e:
                detail = _decrire_erreur_gemini(e) if hasattr(e, "code") else f"{type(e).__name__}: {e}"
                print(f"⚠️ renommage des groupes : {detail}")
                with graph_lock:
                    graph_job["warnings"].append(f"noms de groupes proches ({', '.join(courant)[:120]}) : erreur Gemini ({detail[:200]}), noms inchangés")
                break
            cles = {_cle_nom(g): g for g in courant}
            prop = {}
            for k, v in brut.items():
                g = cles.get(_cle_nom(_txt(k)))
                v = re.sub(r"\s*(?:…|\.{2,})\s*$", "", _txt(v)) if isinstance(v, str) else ""
                if g and v:
                    prop[g] = v[:40]
            final = {g: prop.get(g, g) for g in amas}
            tous = [final[g] for g in amas] + autres
            if len(set(_cle_nom(x) for x in tous)) == len(tous) and not _groupes_en_conflit(tous):
                nouveaux = final
                break
            # encore des conflits : on ne redemande que pour les groupes qui en ont encore
            restant = {x for c in _groupes_en_conflit(tous) for x in c}
            courant = [g for g in amas if final[g] in restant] or list(amas)
            autres = [x for x in tous if x not in [final[g] for g in courant]]
            nouveaux = {}
        if not nouveaux:
            with graph_lock:
                graph_job["warnings"].append(f"noms de groupes encore trop proches : {', '.join(amas)[:150]} (inchangés)")
            continue
        for ancien, nom in nouveaux.items():
            if nom != ancien:
                for d, g in list(parent.items()):
                    if g == ancien:
                        parent[d] = nom
                contenu[nom] = contenu.pop(ancien, [])
                renommes += 1
        noms = sorted(set(parent.values()))
        print(f"🏷️ groupes renommés : {json.dumps(nouveaux, ensure_ascii=False)}")
    return parent, renommes

TITRES_BATCH = 40

def _nettoyer_titre(t) -> str:
    """Titre court : 3 à 6 mots (au plus 8 tolérés puis coupés à 6), sans guillemets ni point final ni « … »."""
    t = re.sub(r"\s+", " ", _txt(t)).strip(" \"'«»“”.…")
    mots = t.split(" ") if t else []
    if len(mots) > 8:
        mots = mots[:6]
    return " ".join(mots)[:70]

async def _generer_titres_courts(ws, ws_st, details, parent, notes, existants):
    """Remplit Graphe.Titre_court (3 à 6 mots, dans la langue de la note, arabe pour l'arabe) pour les notes qui n'en ont pas.
    Les titres existants ne sont jamais recalculés. Écriture après chaque lot."""
    a_faire = [(i + 2, n) for i, n in enumerate(notes)
               if not _txt(existants.get(str(i + 2), {}).get("Titre_court")) and (_txt(n.get("Donnée")) or _txt(n.get("Explication")))]
    print(f"🏷️ titres courts : {len(a_faire)} note(s) à titrer sur {len(notes)}")
    if not a_faire:
        return 0
    with graph_lock:
        graph_job.update(phase="Titres courts…", total=len(a_faire), done=0)
    faits = 0
    for debut in range(0, len(a_faire), TITRES_BATCH):
        lot = a_faire[debut:debut + TITRES_BATCH]
        num_lot = debut // TITRES_BATCH + 1
        lignes = [f"{nid} | {_txt(n.get('Donnée'))[:250]} | {_txt(n.get('Explication'))[:150]}" for nid, n in lot]
        prompt = (
            "Pour CHAQUE note ci-dessous (format : id | donnée | explication), écris un TITRE COURT de 3 à 6 mots qui nomme "
            "le SUJET de la note (de quoi elle parle), pas le début de la phrase ni un résumé complet.\n"
            "RÈGLES : même langue que la donnée (donnée en arabe -> titre en arabe, sinon français) ; pas de point final, "
            "pas de guillemets, pas de « … » ; titres distincts entre eux autant que possible.\n"
            "Exemples : « Ibn Khaldoun et la cohésion sociale », « Origine du zéro en mathématiques ».\n"
            "Réponds UNIQUEMENT avec un objet JSON plat {\"<id>\": \"titre\"} (id exact de la première colonne), couvrant toutes les notes.\n\n"
            + "\n".join(lignes))
        cause, mapping = None, {}
        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(client_gemini.models.generate_content, model=GEMINI_MODEL, contents=prompt), timeout=90)
            mapping = _normaliser_mapping(_parser_json_gemini(response.text or ""))
            cause = None if mapping else "réponse Gemini invalide"
        except Exception as e:
            cause = f"erreur Gemini : {(_decrire_erreur_gemini(e) if hasattr(e, 'code') else f'{type(e).__name__}: {e}')[:300]}"
            print(f"⚠️ titres courts lot {num_lot} : {cause}\n{traceback.format_exc()}")
        ok = 0
        for nid, _n in lot:
            t = _nettoyer_titre(mapping.get(str(nid), ""))
            if t:
                existants.setdefault(str(nid), {})["Titre_court"] = t
                ok += 1
        faits += ok
        if ok < len(lot):
            with graph_lock:
                graph_job["warnings"].append(f"titres courts, lot {num_lot} : {cause or 'titres manquants'}, {len(lot) - ok} note(s) sans titre (refaites à la prochaine génération)")
        if ok:
            try:
                await asyncio.to_thread(_ecrire_feuilles_graphe, ws, ws_st, details, parent, notes, existants)
            except Exception as e:
                print(f"⚠️ écriture titres lot {num_lot}\n{traceback.format_exc()}")
                with graph_lock:
                    graph_job["warnings"].append(f"titres courts : écriture dans Google Sheets impossible ({type(e).__name__}: {e})")
        with graph_lock:
            graph_job.update(done=min(debut + len(lot), len(a_faire)), titres=faits)
    return faits


async def generer_sous_themes(force: bool = False) -> dict:
    """Classe en sous-thèmes détaillés les notes qui n'en ont pas encore (Gemini), fusionne les quasi-doublons,
    puis regroupe les détails en au plus GROUPES_MAX groupes larges. Graphe : Sous_theme = groupe, Detail = détail fin ;
    Sous_themes : groupes + détails (Niveau, Parent). Les notes déjà classées ne sont recalculées que si force=True.
    Retourne {note_id: groupe}. Note_ID = numéro de ligne de la note dans la feuille principale."""
    notes = await asyncio.to_thread(get_all_notes)
    ws = await asyncio.to_thread(init_graph_sheet)
    ws_st = await asyncio.to_thread(init_sous_themes_sheet)
    await asyncio.to_thread(_resoudre_modele_gemini)
    lignes_graphe = await asyncio.to_thread(ws.get_all_records)
    lignes_officiel = await asyncio.to_thread(ws_st.get_all_records)
    existants = {_txt(r.get("Note_ID")): r for r in lignes_graphe}

    details, parent, details_off = _charger_classement(notes, lignes_graphe, lignes_officiel)
    if force:
        details, parent = {}, {}
    a_faire = [(i + 2, n) for i, n in enumerate(notes) if (i + 2) not in details]

    # Liste officielle des détails : feuille Sous_themes + détails déjà présents dans Graphe
    officiels = list(dict.fromkeys(details_off + list(details.values())))
    print(f"🧩 generer_sous_themes : {len(a_faire)} note(s) à classer sur {len(notes)} "
          f"(force={force}), {len(officiels)} détails officiels, {len(set(parent.values()))} groupes")
    with graph_lock:
        graph_job.update(total=len(a_faire), done=0,
                         phase="Classement des nouvelles notes…" if a_faire else "Aucune nouvelle note à classer")

    for debut in range(0, len(a_faire), GRAPH_BATCH):
        lot = a_faire[debut:debut + GRAPH_BATCH]
        num_lot = debut // GRAPH_BATCH + 1
        lignes = [
            f"{nid} | {_txt(n.get('Thème'))} | {_txt(n.get('Source'))} | "
            f"{_txt(n.get('Donnée'))[:200]} | {_txt(n.get('Explication'))[:200]}"
            for nid, n in lot
        ]
        par_groupe = {}
        for d in officiels:
            par_groupe.setdefault(parent.get(d, "(sans groupe)"), []).append(d)
        prompt = (
            "Tu organises une base de notes de connaissance. Pour CHAQUE note ci-dessous "
            "(format : id | thème | source | donnée | explication), choisis un sous-thème détaillé court "
            "(2 à 4 mots, en français) PLUS PRÉCIS que le thème.\n"
            "RÈGLES :\n"
            "- Le sous-thème ne doit JAMAIS être le thème lui-même ni un synonyme du thème. "
            "Exemples : thème Histoire -> « Conquête du Maghreb », « Califat abbasside » ; "
            "thème Sciences -> « Astronomie arabe », « Neurosciences » ; jamais « Histoire » ou « Sciences ».\n"
            "- Une LISTE OFFICIELLE de sous-thèmes détaillés existe (ci-dessous, rangés par groupe). Réutilise EXACTEMENT un sous-thème "
            "de cette liste dès qu'il convient. Ne crée un nouveau sous-thème que si AUCUN ne convient, et ne crée JAMAIS un nom proche "
            "d'un nom existant (mêmes mots-clés, singulier/pluriel, synonyme : « Jurisprudence rituelle » si « Jurisprudence islamique » existe).\n"
            f"- Liste officielle par groupe : {json.dumps(par_groupe, ensure_ascii=False)}\n"
            "- Réponds UNIQUEMENT avec un objet JSON plat {\"<id>\": \"sous-thème\"} où <id> est le numéro "
            "exact de la première colonne (ex : {\"2\": \"Conquête du Maghreb\"}), couvrant toutes les notes.\n\n"
            + "\n".join(lignes)
        )
        print(f"🧩 generer_sous_themes lot {num_lot} prompt ({len(prompt)} car.) :\n{prompt[:500]}")
        mapping, cause, modele = {}, None, GEMINI_MODEL
        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(client_gemini.models.generate_content, model=modele, contents=prompt),
                timeout=90,
            )
            brut_txt = response.text or ""
            print(f"🧩 generer_sous_themes lot {num_lot} modèle={modele} réponse brute ({len(brut_txt)} car.) :\n{brut_txt[:1500]}")
            mapping = _normaliser_mapping(_parser_json_gemini(brut_txt))
            cause = None if mapping else f"réponse Gemini invalide ({modele})"
        except Exception as e:
            detail = _decrire_erreur_gemini(e)
            cause = f"erreur Gemini avec {modele} : {detail[:400]}"
            print(f"⚠️ generer_sous_themes lot {num_lot} modèle={modele} : {detail}\n{traceback.format_exc()}")
        print(f"🧩 generer_sous_themes lot {num_lot} mapping normalisé ({len(mapping)}/{len(lot)}) : "
              f"{json.dumps(mapping, ensure_ascii=False)[:1500]}")
        par_cle = {_cle_nom(o): o for o in officiels}
        nb_ignorees = 0
        for nid, n in lot:
            theme = _txt(n.get("Thème")) or "Autre"
            st = mapping.get(str(nid), "")
            if st:
                st = _aligner_sur_officiel(st, par_cle)
            if not st or st.casefold() == theme.casefold():
                nb_ignorees += 1  # pas de sous-thème enregistré : la note sera retraitée à la prochaine génération
                continue
            details[nid] = st
            if st not in officiels:
                officiels.append(st)
                par_cle[_cle_nom(st)] = st
        print(f"🧩 generer_sous_themes lot {num_lot} : {nb_ignorees} note(s) non classée(s) sur {len(lot)}")
        if nb_ignorees:
            raison = cause or "sous-thèmes manquants ou identiques au thème"
            with graph_lock:
                graph_job["warnings"].append(
                    f"lot {num_lot} : {raison}, {nb_ignorees} notes non classées (retraitées à la prochaine génération)")
        try:  # après chaque lot : Graphe + Sous_themes à jour (nouveaux détails sans groupe en attendant le regroupement)
            await asyncio.to_thread(_ecrire_feuilles_graphe, ws, ws_st, details, parent, notes, existants)
        except Exception as e:
            print(f"⚠️ écriture feuilles lot {num_lot}\n{traceback.format_exc()}")
            with graph_lock:
                graph_job["warnings"].append(f"lot {num_lot} : écriture dans Google Sheets impossible ({type(e).__name__}: {e})")
        with graph_lock:
            graph_job["done"] = min(debut + len(lot), len(a_faire))

    # 1) Fusion des quasi-doublons parmi les détails : TOUJOURS exécutée, un seul appel Gemini sur la liste de Sous_themes.
    with graph_lock:
        graph_job["phase"] = "Fusion des quasi-doublons…"
    await asyncio.to_thread(_ecrire_feuilles_graphe, ws, ws_st, details, parent, notes, existants)  # synchronise d'abord
    lignes_officiel = await asyncio.to_thread(ws_st.get_all_records)
    compte = {}
    for r in lignes_officiel:
        if _txt(r.get("Niveau")).lower() == "groupe":
            continue
        try:
            compte[_txt(r.get("Nom"))] = int(float(_txt(r.get("Nb_notes")) or 0))
        except ValueError:
            compte[_txt(r.get("Nom"))] = 0
    table = await _fusionner_sous_themes(compte)
    if table:
        details = {nid: table.get(d, d) for nid, d in details.items()}
        for ancien, final in table.items():  # le groupe de l'ancien détail passe au détail final s'il n'en a pas
            g = parent.pop(ancien, None)
            if g and final not in parent:
                parent[final] = g
    nb_fusions = len(table)
    print(f"🧩 generer_sous_themes : {nb_fusions} fusion(s) appliquée(s)")

    # 2) Regroupement des détails en groupes larges (complet la 1re fois / ?force=1, sinon seulement les nouveaux détails)
    with graph_lock:
        graph_job.update(fusions=nb_fusions, phase="Regroupement en groupes…")
    parent = await _regrouper_details(details, parent, notes)
    # 3) Noms de groupes distincts (redemande des noms plus précis seulement pour les groupes aux noms trop proches)
    with graph_lock:
        graph_job["phase"] = "Vérification des noms de groupes…"
    parent, renommes = await _distinguer_groupes(details, parent, notes)
    await asyncio.to_thread(_ecrire_feuilles_graphe, ws, ws_st, details, parent, notes, existants)
    nb_groupes = len(set(parent.values()))
    # 4) Titres courts des notes qui n'en ont pas encore
    nb_titres = await _generer_titres_courts(ws, ws_st, details, parent, notes, existants)
    with graph_lock:
        graph_job.update(groupes=nb_groupes, renommes=renommes, titres=nb_titres,
                         phase=f"Terminé : {nb_fusions} fusion{'s' if nb_fusions > 1 else ''}, {nb_groupes} groupe{'s' if nb_groupes > 1 else ''}, "
                               f"{nb_titres} titre{'s' if nb_titres > 1 else ''} court{'s' if nb_titres > 1 else ''}")
    return {nid: parent.get(d) or d for nid, d in details.items()}

def _run_graph_job(force: bool = False):
    try:
        asyncio.run(generer_sous_themes(force=force))
    except Exception as e:
        print(f"❌ generer_sous_themes\n{traceback.format_exc()}")
        with graph_lock:
            graph_job["error"] = f"{type(e).__name__}: {e}"
    finally:
        with graph_lock:
            graph_job.update(running=False, finished=True)

# ── Liens entre notes (étape 2) ───────────────────────────────────────────────

LIENS_SHEET_NAME = "Liens"
LIENS_COLONNES = ["Note_A", "Note_B", "Type", "Raison", "Force"]
LIENS_VOISINS = 5          # voisines gardées par note
LIENS_SEUIL = float(os.environ.get("LIENS_SEUIL", "0.65"))  # similarité cosinus minimale pour proposer une paire
LIENS_VOISINS_INTER = 3     # voisines gardées par note parmi les notes des AUTRES groupes
LIENS_SEUIL_INTER = float(os.environ.get("LIENS_SEUIL_INTER", "0.55"))  # seuil plus bas entre groupes
LIENS_BATCH = 20           # paires par appel Gemini
EMBED_BATCH = 50           # textes par appel d'embeddings
EMBED_CANDIDATS = ["gemini-embedding-2", "gemini-embedding-001"]
liens_job = {"running": False, "done": 0, "total": 0, "phase": "", "error": None,
             "finished": False, "warnings": [], "liens": 0, "nouveaux": 0, "inter": 0}
liens_lock = threading.Lock()
_embed_modele = os.environ.get("EMBEDDING_MODEL", "").strip()

def init_liens_sheet():
    """Crée la feuille 'Liens' si absente (avec ses en-têtes) et la retourne."""
    ss = _get_spreadsheet()
    try:
        ws = ss.worksheet(LIENS_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        ws = ss.add_worksheet(title=LIENS_SHEET_NAME, rows=1000, cols=len(LIENS_COLONNES))
    if ws.row_values(1) != LIENS_COLONNES:
        ws.update("A1:E1", [LIENS_COLONNES])
    return ws

def get_liens_rows() -> list:
    return init_liens_sheet().get_all_records()

_ARABE_DECOR = re.compile("[\u064B-\u065F\u0670\u0640\u06D6-\u06ED]")  # voyelles brèves, tatwil, signes coraniques

def _texte_embedding(theme, sous_theme, donnee, explication) -> str:
    """Thème + Sous_theme + Donnée + Explication ; Unicode NFKC, arabe sans diacritiques/tatwil, tronqué."""
    t = " | ".join(x for x in (_txt(theme), _txt(sous_theme), _txt(donnee), _txt(explication)) if x)
    t = unicodedata.normalize("NFKC", t)
    t = _ARABE_DECOR.sub("", t)
    t = re.sub(r"[\u0622\u0623\u0625]", "\u0627", t)  # آ أ إ -> ا
    return re.sub(r"\s+", " ", t).strip()[:2000]

def _modeles_embedding() -> list:
    """Modèles d'embeddings à essayer : EMBEDDING_MODEL, sinon ceux de models.list() qui acceptent embedContent."""
    if os.environ.get("EMBEDDING_MODEL", "").strip():
        return [os.environ["EMBEDDING_MODEL"].strip()]
    dispo = []
    try:
        dispo = [(m.name or "").removeprefix("models/") for m in client_gemini.models.list()
                 if "embedContent" in (m.supported_actions or [])]
    except Exception as e:
        print(f"⚠️ liste des modèles d'embeddings : {_decrire_erreur_gemini(e)}")
    print(f"🔗 modèles embedContent disponibles : {dispo}")
    ordre = [m for m in EMBED_CANDIDATS if m in dispo] + [m for m in dispo if m not in EMBED_CANDIDATS]
    return ordre or EMBED_CANDIDATS

def _embedder(textes: list) -> list:
    """Embeddings d'une liste de textes (par lots). Essaie les modèles dans l'ordre, mémorise celui qui marche."""
    global _embed_modele
    candidats = [_embed_modele] if _embed_modele else _modeles_embedding()
    derniere = None
    for modele in candidats:
        try:
            out = []
            for i in range(0, len(textes), EMBED_BATCH):
                r = client_gemini.models.embed_content(model=modele, contents=textes[i:i + EMBED_BATCH])
                out.extend([list(e.values) for e in r.embeddings])
            if len(out) != len(textes):
                raise ValueError(f"{len(out)} embeddings reçus pour {len(textes)} textes")
            _embed_modele = modele
            print(f"🔗 embeddings OK avec {modele} ({len(out)} textes)")
            return out
        except Exception as e:
            derniere = e
            print(f"⚠️ embeddings avec {modele} : {_decrire_erreur_gemini(e)}")
    raise RuntimeError(f"embeddings impossibles : {_decrire_erreur_gemini(derniere)}")

def _paires_voisines(vecs: dict, k=LIENS_VOISINS, seuil=None) -> dict:
    """{note_id: vecteur} -> {(a, b): similarité} avec a < b : k plus proches voisines par note, sim >= seuil, sans doublon A-B/B-A."""
    seuil = LIENS_SEUIL if seuil is None else seuil
    ids = list(vecs)
    if len(ids) < 2:
        return {}
    M = np.array([vecs[i] for i in ids], dtype=np.float32)
    norms = np.linalg.norm(M, axis=1, keepdims=True)
    M = M / np.where(norms == 0, 1, norms)
    kk = min(k, len(ids) - 1)
    paires = {}
    for r, a in enumerate(ids):
        sims = M @ M[r]
        sims[r] = -2.0
        for c in np.argpartition(-sims, kk - 1)[:kk]:
            if sims[c] >= seuil:
                cle = (min(a, ids[c]), max(a, ids[c]))
                paires[cle] = max(paires.get(cle, -1.0), float(sims[c]))
    return dict(sorted(paires.items()))

def _paires_inter_groupes(vecs: dict, groupes: dict, k=LIENS_VOISINS_INTER, seuil=None) -> dict:
    """{note_id: vecteur}, {note_id: groupe} -> {(a, b): similarité} (a < b) : pour chaque note, ses k plus proches voisines
    PARMI LES NOTES D'AUTRES GROUPES, sim >= seuil (plus bas que pour le même groupe). Les notes sans groupe sont ignorées."""
    seuil = LIENS_SEUIL_INTER if seuil is None else seuil
    ids = [i for i in vecs if groupes.get(i)]
    if len(ids) < 2:
        return {}
    M = np.array([vecs[i] for i in ids], dtype=np.float32)
    norms = np.linalg.norm(M, axis=1, keepdims=True)
    M = M / np.where(norms == 0, 1, norms)
    g = np.array([groupes[i] for i in ids])
    paires = {}
    for r, a in enumerate(ids):
        sims = M @ M[r]
        sims[g == g[r]] = -2.0                      # exclut son propre groupe (et elle-même)
        autres = int((sims > -2.0).sum())
        if autres == 0:
            continue
        kk = min(k, autres)
        for c in np.argpartition(-sims, kk - 1)[:kk]:
            if sims[c] >= seuil:
                cle = (min(a, ids[c]), max(a, ids[c]))
                paires[cle] = max(paires.get(cle, -1.0), float(sims[c]))
    return dict(sorted(paires.items()))

def _vers_bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "vrai", "oui", "yes", "1")
    return bool(v)

def _normaliser_liens(brut) -> dict:
    """Réponse Gemini -> {str(num_paire): {"type","raison","force"}} pour les seules paires avec un lien réel.
    Accepte {"3": {...}}, {"paires": {...}}, [{"id": 3, ...}], clés "Paire 3" ; type normalisé, force bornée 1-5."""
    items = []
    if isinstance(brut, dict):
        if len(brut) == 1:
            k, v = next(iter(brut.items()))
            if isinstance(v, (dict, list)) and not re.search(r"\d", str(k)):  # enveloppe {"liens": ...}
                return _normaliser_liens(v)
        items = [(k, v) for k, v in brut.items() if isinstance(v, dict)]
    elif isinstance(brut, list):
        for it in brut:
            if isinstance(it, dict):
                k = next((it[c] for c in ("id", "paire", "pair", "p", "num") if c in it), None)
                if k is not None:
                    items.append((k, it))
    out = {}
    for k, it in items:
        m = re.search(r"\d+", str(k))
        if not m:
            continue
        lien = next((it[c] for c in ("lien", "link", "lien_reel", "lien_réel", "related") if c in it), False)
        if not _vers_bool(lien):
            continue
        t = _txt(it.get("type", "")).lower()
        typ = "opposé" if re.search(r"oppos|contradi|contrair|contre", t) else "similaire"
        raison = _txt(it.get("raison", it.get("reason", "")))[:300]
        if not raison:
            continue
        try:
            force = max(1, min(5, int(round(float(it.get("force", 3))))))
        except (TypeError, ValueError):
            force = 3
        out[str(int(m.group()))] = {"type": typ, "raison": raison, "force": force}
    return out

def _resume_note(n: dict, st: str) -> str:
    return (f"[{_txt(n.get('Thème'))} / {st or '?'}] {_txt(n.get('Source'))} — "
            f"{_txt(n.get('Donnée'))[:300]} || {_txt(n.get('Explication'))[:300]}")

async def generer_liens(force: bool = False) -> list:
    """Embeddings -> voisines de même groupe (5) + voisines d'AUTRES groupes (3, seuil plus bas) -> jugement par lots (Gemini, « aucun lien » possible)
    -> nouveaux liens AJOUTÉS à la feuille 'Liens' (jamais de recalcul de l'existant, sans doublon A-B = B-A). force=True : remplace tout."""
    def maj(**kw):
        with liens_lock:
            liens_job.update(kw)
    def warn(msg):
        print(f"⚠️ generer_liens : {msg}")
        with liens_lock:
            liens_job["warnings"].append(msg)

    maj(phase="Lecture des notes…")
    notes = await asyncio.to_thread(get_all_notes)
    graphe = await asyncio.to_thread(get_graph_rows)
    ligne_graphe = {int(re.sub(r"\.0+$", "", _txt(r.get("Note_ID")))): r
                    for r in graphe if re.fullmatch(r"\d+(\.0+)?", _txt(r.get("Note_ID")))}
    sous_themes = {nid: _txt(r.get("Detail")) or _txt(r.get("Sous_theme")) for nid, r in ligne_graphe.items()}
    groupes = {nid: _txt(r.get("Sous_theme")) or _txt(r.get("Detail")) for nid, r in ligne_graphe.items()}
    groupes = {nid: g for nid, g in groupes.items() if g}
    ws = await asyncio.to_thread(init_liens_sheet)
    if not groupes:
        warn("feuille Graphe vide : lance d'abord « Générer les sous-thèmes » (pas de liens entre groupes possibles, liens moins précis)")
    existants = set()
    if not force:
        for r in await asyncio.to_thread(ws.get_all_records):
            a, b = _id_note(r.get("Note_A")), _id_note(r.get("Note_B"))
            if a is not None and b is not None and a != b:
                existants.add((min(a, b), max(a, b)))

    # 1. embeddings (Note_ID = numéro de ligne, comme dans la feuille Graphe)
    ids, textes = [], []
    for i, n in enumerate(notes):
        nid = i + 2
        t = _texte_embedding(n.get("Thème"), sous_themes.get(nid, ""), n.get("Donnée"), n.get("Explication"))
        if t:
            ids.append(nid)
            textes.append(t)
    maj(phase=f"Embeddings de {len(ids)} notes…", total=0, done=0)
    vecs_liste = await asyncio.to_thread(_embedder, textes)
    vecs = dict(zip(ids, vecs_liste))

    # 2. paires candidates : même groupe (5 voisines) + autres groupes (3 voisines) ; on écarte celles déjà dans « Liens »
    memes = await asyncio.to_thread(_paires_voisines, vecs)
    inter = await asyncio.to_thread(_paires_inter_groupes, vecs, groupes)
    toutes = dict(memes)
    toutes.update(inter)
    liste = [c for c in sorted(toutes) if c not in existants]
    def est_inter(c):
        a, b = c
        return bool(groupes.get(a) and groupes.get(b) and groupes[a] != groupes[b])
    n_inter = sum(1 for c in liste if est_inter(c))
    print(f"🔗 generer_liens : {len(ids)} notes, {len(liste)} paires à juger ({n_inter} entre groupes, seuils {LIENS_SEUIL}/{LIENS_SEUIL_INTER}), "
          f"{len(existants)} lien(s) déjà présents ignorés")
    maj(phase="Analyse des paires…", total=len(liste), done=0)

    # 3. jugement par lots
    resultats, lots_ok = [], 0
    nb_lots = (len(liste) + LIENS_BATCH - 1) // LIENS_BATCH
    for debut in range(0, len(liste), LIENS_BATCH):
        lot = liste[debut:debut + LIENS_BATCH]
        num_lot = debut // LIENS_BATCH + 1
        blocs = []
        for j, (a, b) in enumerate(lot):
            na, nb_ = notes[a - 2], notes[b - 2]
            marque = " (groupes différents : " + f"« {groupes.get(a)} » / « {groupes.get(b)} »)" if est_inter((a, b)) else ""
            blocs.append(f"Paire {debut + j + 1}{marque}\n  A : {_resume_note(na, sous_themes.get(a, ''))}\n  B : {_resume_note(nb_, sous_themes.get(b, ''))}")
        prompt = (
            "Tu relies des notes de connaissance. Pour CHAQUE paire (A, B) ci-dessous, décide s'il existe un lien RÉEL d'idée : "
            "même idée, même sujet précis, ou idées/auteurs qui se contredisent. Un simple thème large en commun ne suffit pas : "
            "dans ce cas \"lien\" vaut false.\n"
            "Les paires de groupes différents sont proposées par proximité de sens : un vrai lien d'idée y est possible mais RARE. "
            "S'il n'y a aucun lien, réponds \"lien\": false (aucun lien) : ne force JAMAIS un lien.\n"
            "Pour chaque lien réel :\n"
            "- \"type\" : \"similaire\" ou \"opposé\" (opposé = deux auteurs ou idées qui se contredisent) ;\n"
            "- \"raison\" : UNE phrase en français ;\n"
            "- \"force\" : entier de 1 (lien faible) à 5 (lien très fort).\n"
            "Réponds UNIQUEMENT avec un objet JSON dont les clés sont les numéros de paire, par exemple "
            "{\"1\": {\"lien\": true, \"type\": \"similaire\", \"raison\": \"…\", \"force\": 4}, \"2\": {\"lien\": false}}, "
            "couvrant toutes les paires.\n\n" + "\n".join(blocs)
        )
        print(f"🔗 lot {num_lot}/{nb_lots} prompt ({len(prompt)} car.) :\n{prompt[:500]}")
        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(client_gemini.models.generate_content, model=GEMINI_MODEL, contents=prompt),
                timeout=120)
            brut_txt = response.text or ""
            print(f"🔗 lot {num_lot} réponse brute :\n{brut_txt[:1500]}")
            brut = _parser_json_gemini(brut_txt) if ("{" in brut_txt or "[" in brut_txt) else None
            if not isinstance(brut, (dict, list)):
                raise ValueError("la réponse n'est pas du JSON")
            juges = _normaliser_liens(brut)
            print(f"🔗 lot {num_lot} : {len(juges)} lien(s) réel(s) sur {len(lot)} paires")
            lots_ok += 1
            for j, (a, b) in enumerate(lot):
                r = juges.get(str(debut + j + 1))
                if r:
                    resultats.append([a, b, r["type"], r["raison"], r["force"]])
            if not juges and len(lot) > 3 and not any(est_inter(c) for c in lot):
                warn(f"lot {num_lot} : aucune paire retenue sur {len(lot)} (réponse vide ou sans lien réel)")
        except Exception as e:
            detail = _decrire_erreur_gemini(e) if hasattr(e, "code") else f"{type(e).__name__}: {e}"
            warn(f"lot {num_lot}/{nb_lots} : réponse Gemini invalide ou erreur ({detail[:300]}), {len(lot)} paires ignorées")
            print(traceback.format_exc())
        maj(done=min(debut + len(lot), len(liste)), nouveaux=len(resultats), liens=(0 if force else len(existants)) + len(resultats),
            inter=sum(1 for r in resultats if est_inter((r[0], r[1]))))

    # 4. écriture : on AJOUTE les nouveaux liens (ou, avec force, on remplace tout) ; si TOUS les lots ont échoué on ne touche à rien
    if nb_lots and lots_ok == 0:
        warn("tous les lots ont échoué : les liens existants sont conservés")
        return []
    resultats.sort(key=lambda r: (-r[4], r[0], r[1]))
    def _ecrire():
        if force:
            ws.batch_clear(["A2:E"])
            if resultats:
                ws.update(f"A2:E{len(resultats) + 1}", resultats)
        elif resultats:
            ws.append_rows(resultats, value_input_option="RAW")
    await asyncio.to_thread(_ecrire)
    n_int = sum(1 for r in resultats if est_inter((r[0], r[1])))
    total = len(resultats) if force else len(existants) + len(resultats)
    maj(liens=total, nouveaux=len(resultats), inter=n_int,
        phase=f"Terminé : {len(resultats)} nouveau{'x' if len(resultats) > 1 else ''} lien{'s' if len(resultats) > 1 else ''}, dont {n_int} entre groupes")
    return resultats

def _run_liens_job(force: bool = False):
    try:
        asyncio.run(generer_liens(force=force))
    except Exception as e:
        print(f"❌ generer_liens\n{traceback.format_exc()}")
        with liens_lock:
            liens_job["error"] = f"{type(e).__name__}: {e}"
    finally:
        with liens_lock:
            liens_job.update(running=False, finished=True)

# ── Flask API ─────────────────────────────────────────────────────────────────

@flask_app.route("/")
def index():
    return send_from_directory(".", "index.html")

@flask_app.route("/api/notes")
def api_notes():
    try:
        notes = get_all_notes()
        return jsonify({"success": True, "notes": notes})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/export-pdf")
def export_pdf_web():
    try:
        notes = get_all_notes()
        theme = request.args.get("theme", "").strip()
        source = request.args.get("source", "").strip()
        q = request.args.get("q", "").strip().lower()
        if theme:
            notes = [n for n in notes if (n.get("Thème") or "Autre") == theme]
        if source:
            notes = [n for n in notes if (n.get("Source") or "").split(":")[0].strip() == source]
        if q:
            notes = [n for n in notes if any(q in str(v).lower() for v in n.values())]
        buf = io.BytesIO()
        styles = getSampleStyleSheet()
        cell_style = ParagraphStyle("c", parent=styles["Normal"], fontSize=7, leading=10)
        head_style = ParagraphStyle("h", parent=styles["Normal"], fontSize=7, leading=10,
                                     textColor=colors.white, fontName="Helvetica-Bold")
        doc = SimpleDocTemplate(buf, pagesize=A4,
                                leftMargin=1.5*cm, rightMargin=1.5*cm,
                                topMargin=2*cm, bottomMargin=2*cm)
        story = [Paragraph("Mes Notes", styles["Title"]), Spacer(1, 0.5*cm)]
        entete = [Paragraph(c, head_style) for c in COLONNES]
        donnees = [entete] + [
            [Paragraph(str(n.get(c) or ""), cell_style) for c in COLONNES]
            for n in notes
        ]
        largeurs = [2.5*cm, 3.5*cm, 2*cm, 4*cm, 4*cm, 2.5*cm, 1.5*cm]
        table = Table(donnees, colWidths=largeurs, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#3C3489")),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F4F4F8")]),
            ("GRID", (0,0), (-1,-1), 0.3, colors.HexColor("#CCCCCC")),
            ("VALIGN", (0,0), (-1,-1), "TOP"),
            ("TOPPADDING", (0,0), (-1,-1), 4),
            ("BOTTOMPADDING", (0,0), (-1,-1), 4),
            ("LEFTPADDING", (0,0), (-1,-1), 4),
        ]))
        story.append(table)
        doc.build(story)
        buf.seek(0)
        response = make_response(buf.read())
        response.headers["Content-Type"] = "application/pdf"
        response.headers["Content-Disposition"] = "inline; filename=mes_notes.pdf"
        return response
    except Exception as e:
        return f"Erreur : {str(e)}", 500

@flask_app.route("/api/update-lien", methods=["POST"])
def api_update_lien():
    try:
        data = request.get_json(force=True)
        idx = int(data.get("idx", -1))
        lien = str(data.get("lien", "")).strip()
        if not lien.startswith(("http://", "https://")):
            return jsonify({"success": False, "error": "URL invalide"}), 400
        notes = get_all_notes()
        if idx < 0 or idx >= len(notes):
            return jsonify({"success": False, "error": "Index invalide"}), 400
        n = notes[idx]
        row = idx + 2  # ligne 1 = en-tête
        note_updated = {
            "theme": n.get("Thème", ""), "source": n.get("Source", ""),
            "reference": n.get("Référence", ""), "donnee": n.get("Donnée", ""),
            "explication": n.get("Explication", ""), "traduction_fr": n.get("Traduction FR", ""),
            "lien": lien, "notes_liees": n.get("Notes liées", ""),
        }
        update_row(row, note_updated)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/api/update-note", methods=["POST"])
def api_update_note():
    try:
        data = request.get_json(force=True)
        idx = int(data.get("index", -1))
        champs = data.get("champs", {})
        notes = get_all_notes()
        if idx < 0 or idx >= len(notes):
            return jsonify({"success": False, "error": "Index invalide"}), 400
        n = notes[idx]
        row = idx + 2
        note_updated = {
            "theme": champs.get("theme", n.get("Thème", "")),
            "source": champs.get("source", n.get("Source", "")),
            "reference": champs.get("reference", n.get("Référence", "")),
            "donnee": n.get("Donnée", ""),
            "explication": champs.get("explication", n.get("Explication", "")),
            "traduction_fr": n.get("Traduction FR", ""),
            "lien": n.get("Lien", ""),
            "notes_liees": n.get("Notes liées", ""),
        }
        update_row(row, note_updated)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/api/delete-note", methods=["POST"])
def api_delete_note():
    try:
        data = request.get_json(force=True)
        idx = int(data.get("idx", -1))
        notes = get_all_notes()
        if idx < 0 or idx >= len(notes):
            return jsonify({"success": False, "error": "Index invalide"}), 400
        delete_row(idx + 2)  # ligne 1 = en-tête
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/api/vocal", methods=["POST"])
def api_vocal():
    try:
        if 'audio' not in request.files:
            return jsonify({"success": False, "error": "Pas d'audio reçu"}), 400
        f = request.files['audio']
        audio_data = f.read()
        if not audio_data:
            return jsonify({"success": False, "error": "Fichier audio vide"}), 400
        # Normalise le mime type (supprime les paramètres codec)
        mime_type = (f.content_type or 'audio/webm').split(';')[0].strip()
        return jsonify(asyncio.run(_pipeline_vocal(audio_data, mime_type)))
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

async def _pipeline_vocal(audio_data: bytes, mime_type: str) -> dict:
    """Transcrit, structure, et sauvegarde une note audio enregistrée depuis le web."""
    try:
        resp = await asyncio.wait_for(
            asyncio.to_thread(
                client_gemini.models.generate_content,
                model=GEMINI_MODEL,
                contents=[
                    types.Part.from_bytes(data=audio_data, mime_type=mime_type),
                    "Transcris exactement ce message vocal en gardant la langue originale "
                    "(français, arabe, dialecte tunisien, anglais…). "
                    "Réponds uniquement avec la transcription, sans aucun texte autour. "
                    "Si le texte transcrit contient des mots arabes, ajoute les voyelles (tashkeel / harakat) "
                    "sur les mots principaux pour faciliter la lecture et la prononciation.",
                ],
            ),
            timeout=30,
        )
        texte = resp.text.strip()
    except asyncio.TimeoutError:
        return {"success": False, "error": "⏱️ Transcription trop longue (> 30 s)"}
    except Exception:
        return {"success": False, "error": "❌ Erreur de transcription"}

    data = await structurer(texte)

    traduction = data.get("traduction_fr") or ""
    if not traduction and contient_arabe(texte):
        parties = [p for p in [data.get("donnee"), data.get("explication")] if p]
        try:
            traduction = await traduire_fr(" — ".join(parties))
        except (asyncio.TimeoutError, Exception):
            pass

    note = {
        "theme": cap(data.get("theme") or "Autre"),
        "source": cap(data.get("source") or ""),
        "reference": str(data.get("reference")) if data.get("reference") else "",
        "donnee": cap(data.get("donnee") or texte),
        "explication": cap(data.get("explication") or ""),
        "traduction_fr": traduction,
        "lien": "",
        "notes_liees": "",
    }

    existing = get_all_notes()
    if note["source"]:
        note["source"] = normaliser_source(note["source"], existing)
    save_to_sheet(note)

    return {
        "success": True,
        "transcription": texte,
        "note_idx": len(existing),   # index 0-based de la ligne créée
        "note_raw": {
            "Thème": note["theme"], "Source": note["source"],
            "Référence": note["reference"], "Donnée": note["donnee"],
            "Explication": note["explication"], "Traduction FR": note["traduction_fr"],
            "Lien": note["lien"], "Notes liées": "",
        },
    }

@flask_app.route("/api/photo", methods=["POST"])
def api_photo():
    try:
        if 'photo' not in request.files:
            return jsonify({"success": False, "error": "Pas de photo reçue"}), 400
        f = request.files['photo']
        img_data = f.read()
        if not img_data:
            return jsonify({"success": False, "error": "Fichier vide"}), 400
        mime_type = (f.content_type or 'image/jpeg').split(';')[0].strip()
        return jsonify(asyncio.run(_pipeline_photo(img_data, mime_type)))
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

async def _pipeline_photo(img_data: bytes, mime_type: str) -> dict:
    # 1. Tentative ISBN
    isbn = await lire_isbn_gemini(img_data)
    if isbn:
        livre = await asyncio.to_thread(google_books, isbn)
        if livre and livre["titre"]:
            source = cap(f"Livre de {livre['auteur']}") if livre["auteur"] else "Livre"
            note = {
                "theme": "Référence",
                "source": normaliser_source(source, get_all_notes()),
                "reference": isbn,
                "donnee": cap(livre["titre"]),
                "explication": cap(livre["description"]) if livre["description"] else "",
                "traduction_fr": "",
                "lien": livre["lien"],
                "notes_liees": "",
            }
            save_to_sheet(note)
            return {
                "success": True,
                "texte_original": f"ISBN : {isbn}",
                "note_raw": {
                    "Thème": note["theme"], "Source": note["source"],
                    "Référence": note["reference"], "Donnée": note["donnee"],
                    "Explication": note["explication"], "Traduction FR": "",
                    "Lien": note["lien"], "Notes liées": "",
                },
            }

    # 2. Extraction de texte / note
    themes_str = ", ".join(THEMES_PRINCIPAUX)
    prompt_texte = (
        "Tu es un expert OCR spécialisé en arabe et français. "
        "Lis cette image MOT PAR MOT, de droite à gauche pour l'arabe.\n\n"
        "ÉTAPE 1 — TRANSCRIPTION BRUTE :\n"
        "Lis chaque ligne du texte visible sur la photo dans l'ordre exact d'apparition. "
        "Ne saute aucun mot, ne réorganise pas, ne corrige pas. "
        "Pour l'arabe : respecte l'ordre RTL (droite → gauche), préserve chaque lettre, "
        "chaque voyelle (tashkeel : فَتْحَة، كَسْرَة، ضَمَّة، سُكُون، شَدَّة) exactement comme sur la photo.\n\n"
        "ÉTAPE 2 — RETOURNE ce JSON valide sans markdown :\n"
        "{\n"
        f'  "theme": "parmi : {themes_str}. Sinon crée un thème pertinent.",\n'
        '  "source": "titre de livre ou auteur visible sur la photo. null sinon.",\n'
        '  "reference": "numéro de page si visible. null sinon.",\n'
        '  "donnee": "si arabe : le texte arabe complet, mot par mot dans l\'ordre exact, avec tashkeel. Si français : citation ou concept principal.",\n'
        '  "explication": "résumé du passage en 2-3 phrases dans la langue du texte.",\n'
        '  "traduction_fr": "si arabe : traduction française complète et fidèle. Si français : null.",\n'
        '  "texte_complet": "TOUT le texte de la photo transcrit mot par mot, ligne par ligne, sans rien omettre ni modifier."\n'
        "}\n\n"
        "RÈGLES CRITIQUES :\n"
        "- Ne jamais sauter un mot, même difficile à lire → écris [?] si illisible\n"
        "- Ne jamais inverser deux mots\n"
        "- Arabe + traduction française sur la même photo → arabe dans donnee, traduction dans traduction_fr\n"
        "- Manuscrit → transcris fidèlement, mot par mot"
    )
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                client_gemini.models.generate_content,
                model=GEMINI_MODEL,
                contents=[
                    types.Part.from_bytes(data=img_data, mime_type=mime_type),
                    prompt_texte,
                ],
            ),
            timeout=45,
        )
        match = re.search(r"\{.*\}", response.text.strip(), re.DOTALL)
        if not match:
            return {"success": False, "error": "📷 Je n'arrive pas à lire le texte sur cette photo. Essaie avec une meilleure luminosité ou un cadrage plus proche."}
        data = json.loads(match.group())
    except asyncio.TimeoutError:
        return {"success": False, "error": "⏱️ Analyse trop longue. Réessaie dans quelques secondes."}
    except Exception as e:
        return {"success": False, "error": str(e)}

    if not data.get("donnee") and not data.get("texte_complet"):
        return {"success": False, "error": "📷 Je n'arrive pas à lire le texte sur cette photo. Essaie avec une meilleure luminosité ou un cadrage plus proche."}

    note = {
        "theme": cap(data.get("theme") or "Autre"),
        "source": cap(data.get("source") or ""),
        "reference": str(data.get("reference")) if data.get("reference") else "",
        "donnee": cap(data.get("donnee") or ""),
        "explication": cap(data.get("explication") or ""),
        "traduction_fr": data.get("traduction_fr") or "",
        "lien": "",
        "notes_liees": "",
    }
    if note["source"]:
        note["source"] = normaliser_source(note["source"], get_all_notes())
    save_to_sheet(note)

    return {
        "success": True,
        "texte_original": data.get("texte_complet") or "",
        "note_raw": {
            "Thème": note["theme"], "Source": note["source"],
            "Référence": note["reference"], "Donnée": note["donnee"],
            "Explication": note["explication"], "Traduction FR": note["traduction_fr"],
            "Lien": note["lien"], "Notes liées": note["notes_liees"],
        },
    }

@flask_app.route("/api/photo-multi", methods=["POST"])
def api_photo_multi():
    try:
        photos = request.files.getlist('photos')
        if not photos:
            return jsonify({"success": False, "error": "Pas de photos reçues"}), 400
        img_list = [(f.read(), (f.content_type or 'image/jpeg').split(';')[0].strip()) for f in photos if f]
        img_list = [(d, m) for d, m in img_list if d]
        if not img_list:
            return jsonify({"success": False, "error": "Fichiers vides"}), 400
        return jsonify(asyncio.run(_pipeline_multi_photo(img_list)))
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

async def _pipeline_multi_photo(img_list: list) -> dict:
    themes_str = ", ".join(THEMES_PRINCIPAUX)
    n = len(img_list)
    prompt = (
        f"Tu reçois {n} photo(s) qui font partie du même document ou passage. "
        "Lis-les dans l'ordre et synthétise en UNE SEULE note.\n\n"
        "ÉTAPE 1 — Lis chaque image mot par mot dans l'ordre des photos, RTL pour l'arabe.\n\n"
        "ÉTAPE 2 — Retourne ce JSON valide sans markdown :\n"
        "{\n"
        f'  "theme": "parmi : {themes_str}. Sinon crée un thème pertinent.",\n'
        '  "source": "titre de livre ou auteur visible. null sinon.",\n'
        '  "reference": "pages si visibles (ex: p.12-14). null sinon.",\n'
        '  "donnee": "si arabe : texte arabe complet mot par mot avec tashkeel. Si français : citation ou concept principal.",\n'
        '  "explication": "synthèse intelligente de tout le contenu en 2-4 phrases.",\n'
        '  "traduction_fr": "si arabe : traduction française complète. Si français : null.",\n'
        '  "texte_complet": "tout le texte de toutes les photos dans l\'ordre, sans rien omettre."\n'
        "}\n\n"
        "RÈGLES :\n"
        "- Ne sauter aucun mot, [?] si illisible\n"
        "- Respecter l'ordre RTL pour l'arabe\n"
        "- Préserver le tashkeel\n"
        "- Synthétiser en UNE seule note cohérente"
    )
    contents = [types.Part.from_bytes(data=d, mime_type=m) for d, m in img_list]
    contents.append(prompt)
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                client_gemini.models.generate_content,
                model=GEMINI_MODEL,
                contents=contents,
            ),
            timeout=60,
        )
        match = re.search(r"\{.*\}", response.text.strip(), re.DOTALL)
        if not match:
            return {"success": False, "error": "📷 Impossible d'extraire le texte des photos."}
        data = json.loads(match.group())
    except asyncio.TimeoutError:
        return {"success": False, "error": "⏱️ Analyse trop longue. Réessaie."}
    except Exception as e:
        return {"success": False, "error": str(e)}
    if not data.get("donnee") and not data.get("texte_complet"):
        return {"success": False, "error": "📷 Je n'arrive pas à lire le texte sur ces photos."}
    note = {
        "theme": cap(data.get("theme") or "Autre"),
        "source": cap(data.get("source") or ""),
        "reference": str(data.get("reference")) if data.get("reference") else "",
        "donnee": cap(data.get("donnee") or ""),
        "explication": cap(data.get("explication") or ""),
        "traduction_fr": data.get("traduction_fr") or "",
        "lien": "",
        "notes_liees": "",
    }
    if note["source"]:
        note["source"] = normaliser_source(note["source"], get_all_notes())
    save_to_sheet(note)
    return {
        "success": True,
        "texte_original": data.get("texte_complet") or "",
        "note_raw": {
            "Thème": note["theme"], "Source": note["source"],
            "Référence": note["reference"], "Donnée": note["donnee"],
            "Explication": note["explication"], "Traduction FR": note["traduction_fr"],
            "Lien": note["lien"], "Notes liées": "",
        },
    }

@flask_app.route("/api/link-notes", methods=["POST"])
def api_link_notes():
    try:
        data = request.get_json(force=True)
        idx_from = int(data.get("idx_from", -1))
        idx_to = int(data.get("idx_to", -1))
        notes = get_all_notes()
        if idx_from < 0 or idx_from >= len(notes) or idx_to < 0 or idx_to >= len(notes):
            return jsonify({"success": False, "error": "Index invalide"}), 400
        if idx_from == idx_to:
            return jsonify({"success": False, "error": "Impossible de lier une note à elle-même"}), 400
        n_from = notes[idx_from]
        n_to = notes[idx_to]
        target_donnee = _txt(n_to.get("Donnée"))[:60]
        from_donnee = _txt(n_from.get("Donnée"))[:60]
        liens_from = n_from.get("Notes liées", "") or ""
        if target_donnee not in liens_from:
            liens_from = (liens_from + "|" + target_donnee).strip("|")
        liens_to = n_to.get("Notes liées", "") or ""
        if from_donnee not in liens_to:
            liens_to = (liens_to + "|" + from_donnee).strip("|")
        update_row(idx_from + 2, {
            "theme": n_from.get("Thème", ""), "source": n_from.get("Source", ""),
            "reference": n_from.get("Référence", ""), "donnee": n_from.get("Donnée", ""),
            "explication": n_from.get("Explication", ""), "traduction_fr": n_from.get("Traduction FR", ""),
            "lien": n_from.get("Lien", ""), "notes_liees": liens_from,
        })
        update_row(idx_to + 2, {
            "theme": n_to.get("Thème", ""), "source": n_to.get("Source", ""),
            "reference": n_to.get("Référence", ""), "donnee": n_to.get("Donnée", ""),
            "explication": n_to.get("Explication", ""), "traduction_fr": n_to.get("Traduction FR", ""),
            "lien": n_to.get("Lien", ""), "notes_liees": liens_to,
        })
        return jsonify({"success": True, "liens_from": liens_from, "liens_to": liens_to})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/api/graph")
def api_graph():
    try:
        return jsonify({"success": True, "graph": get_graph_rows()})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/api/generer-graphe", methods=["POST"])
def api_generer_graphe():
    """Lance generer_sous_themes() en arrière-plan ; suivre via /api/generer-graphe/status.
    Par défaut seules les notes sans sous-thème sont traitées ; ?force=1 reclasse toutes les notes."""
    with graph_lock:
        if graph_job["running"]:
            return jsonify({"success": True, "already_running": True})
        graph_job.update(running=True, finished=False, error=None, done=0, total=0, warnings=[], phase="Lecture des notes…", fusions=0, groupes=0, titres=0, renommes=0)
    force = request.args.get("force", "").lower() in ("1", "true", "oui")
    threading.Thread(target=_run_graph_job, args=(force,), daemon=True).start()
    return jsonify({"success": True, "started": True})

@flask_app.route("/api/generer-graphe/status")
def api_generer_graphe_status():
    with graph_lock:
        return jsonify({"success": True, **graph_job})

@flask_app.route("/api/generer-liens", methods=["POST"])
def api_generer_liens():
    """Lance generer_liens() en arrière-plan ; suivre via /api/generer-liens/status."""
    with liens_lock:
        if liens_job["running"]:
            return jsonify({"success": True, "already_running": True})
        liens_job.update(running=True, finished=False, error=None, done=0, total=0, warnings=[], liens=0, nouveaux=0, inter=0, phase="Démarrage…")
    force = request.args.get("force", "").lower() in ("1", "true", "oui")
    threading.Thread(target=_run_liens_job, args=(force,), daemon=True).start()
    return jsonify({"success": True, "started": True})

@flask_app.route("/api/generer-liens/status")
def api_generer_liens_status():
    with liens_lock:
        return jsonify({"success": True, **liens_job})

@flask_app.route("/api/liens")
def api_liens():
    try:
        return jsonify({"success": True, "liens": get_liens_rows()})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@flask_app.route("/api/gemini-check")
def api_gemini_check():
    """Diagnostic : modèles acceptant generateContent + appel de test sur chaque candidat."""
    out = {"success": True, "modele_actif": GEMINI_MODEL, "modele_force_par_env": _modele_force}
    try:
        out["modeles_generateContent"] = sorted(
            (m.name or "").removeprefix("models/")
            for m in client_gemini.models.list()
            if "generateContent" in (m.supported_actions or []))
    except Exception as e:
        out["modeles_generateContent"] = None
        out["erreur_list"] = _decrire_erreur_gemini(e)
    out["candidats"] = {m: _tester_modele(m) for m in GEMINI_CANDIDATS}
    return jsonify(out)

# ── Carte mentale (étape 3) ───────────────────────────────────────────────────

def _couper_titre(texte, maxi: int = 60) -> str:
    """Coupe sur un espace (jamais en plein mot) et ajoute « … »."""
    t = list(re.sub(r"\s+", " ", _txt(texte)))
    if len(t) <= maxi:
        return "".join(t)
    coupe = "".join(t[:maxi])
    i = coupe.rfind(" ")
    if i > maxi * 0.4:
        coupe = coupe[:i]
    return re.sub(r"[\s,;:.\-–—'’(]+$", "", coupe) + "…"

_RE_ARABE = re.compile("[\u0600-\u06FF]")

def _id_note(v):
    m = re.fullmatch(r"(\d+)(?:\.0+)?", _txt(v))
    return int(m.group(1)) if m else None

def construire_carte(notes: list, graphe: list, sous_themes: list, liens: list) -> dict:
    """JSON prêt à afficher pour la carte. Note id = numéro de ligne dans la feuille Notes (comme Note_ID dans Graphe/Liens).
    groupes : [{nom, theme_principal, nb_notes}] ; notes : [{id, groupe, detail, titre (= Titre_court si présent, sinon début du texte), titre_court, donnee, explication, source, reference, theme}] ;
    liens : [{a, b, type, raison, force}]."""
    classe, titres = {}, {}
    for r in graphe:
        nid = _id_note(r.get("Note_ID"))
        if nid is None:
            continue
        if _txt(r.get("Titre_court")):
            titres[nid] = _txt(r.get("Titre_court"))
        st, det = _txt(r.get("Sous_theme")), _txt(r.get("Detail"))
        if st or det:
            classe[nid] = (st or det, det)
    theme_groupe = {_txt(r.get("Nom")): _txt(r.get("Theme_principal")) for r in sous_themes
                    if _txt(r.get("Niveau")).lower() == "groupe" and _txt(r.get("Nom"))}
    out_notes, nb, themes = [], {}, {}
    for i, n in enumerate(notes):
        nid = i + 2
        groupe, detail = classe.get(nid, ("Non classé", ""))
        donnee, expl = _txt(n.get("Donnée")), _txt(n.get("Explication"))
        titre_brut = (expl or donnee) if _RE_ARABE.search(donnee) else donnee  # même règle que l'interface
        theme = _txt(n.get("Thème")) or "Autre"
        out_notes.append({"id": nid, "groupe": groupe, "detail": detail, "titre": titres.get(nid) or _couper_titre(titre_brut or expl), "titre_court": titres.get(nid, ""),
                          "donnee": donnee, "explication": expl, "source": _txt(n.get("Source")),
                          "reference": _txt(n.get("Référence")), "theme": theme})
        nb[groupe] = nb.get(groupe, 0) + 1
        themes.setdefault(groupe, {})
        themes[groupe][theme] = themes[groupe].get(theme, 0) + 1
    groupes = [{"nom": g, "theme_principal": theme_groupe.get(g) or _principal(themes[g]), "nb_notes": c}
               for g, c in sorted(nb.items(), key=lambda x: (-x[1], x[0]))]
    ids = {n["id"] for n in out_notes}
    out_liens, vus = [], set()
    for r in liens:
        a, b = _id_note(r.get("Note_A")), _id_note(r.get("Note_B"))
        if a is None or b is None or a == b or a not in ids or b not in ids:
            continue
        cle = (min(a, b), max(a, b))
        if cle in vus:
            continue
        vus.add(cle)
        try:
            force = max(1, min(5, int(float(_txt(r.get("Force")) or 3))))
        except ValueError:
            force = 3
        typ = "opposé" if _txt(r.get("Type")).lower().startswith("opp") else "similaire"
        out_liens.append({"a": a, "b": b, "type": typ, "raison": _txt(r.get("Raison")), "force": force})
    return {"groupes": groupes, "notes": out_notes, "liens": out_liens}

def charger_carte() -> dict:
    """Lit Notes, Graphe, Sous_themes et Liens (un seul accès au classeur, sans créer de feuille) et construit la carte."""
    ss = _get_spreadsheet()
    def lire(titre):
        try:
            return ss.worksheet(titre).get_all_records()
        except gspread.exceptions.WorksheetNotFound:
            return []
    return construire_carte(ss.sheet1.get_all_records(), lire(GRAPH_SHEET_NAME),
                            lire(SOUS_THEMES_SHEET_NAME), lire(LIENS_SHEET_NAME))

# ── Bibliothèque de livres (stockage seul ; visible uniquement dans les réponses de « Chercher ») ───────────────

LIVRES_SHEET_NAME = "Livres"
LIVRES_COLONNES = ["Titre", "Auteur", "Editeur", "Langue"]
LIVRES_MAX = 5
# Liste de départ, écrite une seule fois si la feuille est vide. Cases vides = information inconnue (rien n'est inventé).
LIVRES_INITIAUX = """
Tout sur l'économie (ou presque) | | Payot | français
Père riche, père pauvre | Robert T. Kiyosaki | | français
Power (Les 48 lois du pouvoir) | Robert Greene | | français
Avoir le courage de ne pas être aimé | Ichiro Kishimi, Fumitake Koga | | français
Avoir le courage (2e livre, titre à compléter) | Ichiro Kishimi, Fumitake Koga | | français
Ikigai et philosophie japonaise | Tetsugaku Group | | français
Le Chat philosophe | Kwong Kwen Chan | | français
Allah n'est pas obligé | Ahmadou Kourouma | Points | français
Gaza, au carrefour de l'histoire | | | français
Savoir investir en Bourse avec Internet | Rodolphe Vial | | français
La Psychologie de l'argent | Morgan Housel | | français
Comment payer moins d'impôts ? | | | français
Ce livre n'existe pas | | | français
Le Bouquin des méchancetés | François-Xavier Testu | Bouquins | français
La Monnaie et ses mécanismes | Dominique Plihon | | français
Ces gestes qui vous trahissent | Joseph Messinger | | français
Libérez votre cerveau ! | Idriss Aberkane | Pocket | français
Comment se faire des amis | Dale Carnegie | | français
Soufi, mon amour | Elif Shafak | 10/18 | français
Les 7 lois spirituelles du vrai bonheur | Deepak Chopra | | français
Carthage | Khaled Melliti | Tempus | français
Moins ! | Kōhei Saitō | Seuil | français
Introduction à la civilisation musulmane | Mustayeen Ahmed Khan | Albouraq | français
La Femme de ménage | Freida McFadden | City | français
Japonais (méthode) | | | français
Muhammad, l'ultime joyau de la Prophétie | Safiyyu Ar-Rahman Al-Mubarakfuri | | français
Les Misérables (2 tomes) | Victor Hugo | Flammarion | français
L'Histoire de l'islam (3 tomes) | | | français / arabe
Da Vinci Code | Dan Brown | | français
Secret des secrets | Dan Brown | Le Livre de Poche | français
Ne sois pas triste | Dr Aidh El-Qarni | IIPH | français
Prophète (récit, trad. Nabil Aliwan, relecture Rachid Ozi) | | Tawbah | français
Escape game Arsène Lupin (Mes petites énigmes) | | | français
Prophéties et signes de la fin du monde | | Orientica | français
La Vie des Prophètes en Islam (histoires expliquées aux jeunes) | Jawad | | français
Au-delà des caricatures, le vrai visage du Prophète Mohammad | | | français
Il était une fois un homme, une femme… | Myriam Lakhdar-Bounamcha | | français
Ils se marièrent et eurent beaucoup de surprises | Myriam Lakhdar-Bounamcha | | français
Les Intrigues du Diable | | Tawbah | français
L'Incohérence des philosophes | Al-Ghazâlî | | français
Le Sens des versets du Saint Qour'ân | | Darussalam | français / arabe
Aysar at-Tafâsîr, tome 1 | As'ad Mahmûd Hawmad | | arabe
L'Esprit de l'Âme | | Tawbah | français
Le Comte de Monte-Cristo | Alexandre Dumas | | français
L'Islam fondateur de la science | | | français
Le Livre de la Zakât | M. Brahami | | français
Neurosciences | | Contre-dires | français
Vingt mille lieues sous les mers | Jules Verne | | français
Le Rêve / La Bête humaine | Émile Zola | | français
Qui est coupable ? | Hazell Ward | | français
L'Art de la guerre | Sun Tzu | | français
A.B.C. contre Poirot | Agatha Christie | | français
"""

def _livres_initiaux() -> list:
    out = []
    for ligne in LIVRES_INITIAUX.strip().splitlines():
        champs = [c.strip() for c in ligne.split("|")]   # aucun titre ne contient « | »
        if len(champs) != 4:
            raise ValueError(f"liste de livres mal formée : {ligne!r}")
        out.append(champs)
    return out

_livres_lock = threading.Lock()

def init_livres_sheet():
    """Crée la feuille 'Livres' (4 colonnes) si absente. La remplit avec la liste de départ UNIQUEMENT si elle ne contient
    aucun livre (jamais de doublon, jamais d'écrasement de ce qui a été modifié ensuite). Retourne la feuille."""
    with _livres_lock:
        ss = _get_spreadsheet()
        try:
            ws = ss.worksheet(LIVRES_SHEET_NAME)
        except gspread.exceptions.WorksheetNotFound:
            ws = ss.add_worksheet(title=LIVRES_SHEET_NAME, rows=100, cols=len(LIVRES_COLONNES))
            print("📚 feuille « Livres » créée")
        _assurer_colonnes(ws, len(LIVRES_COLONNES))
        valeurs = ws.get_all_values()
        if not valeurs or [c.strip() for c in valeurs[0][:4]] != LIVRES_COLONNES:
            ws.update("A1:D1", [LIVRES_COLONNES])
        if not any(any(c.strip() for c in ligne) for ligne in valeurs[1:]):
            lignes = _livres_initiaux()
            if getattr(ws, "row_count", 0) < len(lignes) + 1:
                ws.add_rows(len(lignes) + 1 - ws.row_count)
            ws.update(f"A2:D{len(lignes) + 1}", lignes)
            print(f"📚 feuille « Livres » remplie une fois : {len(lignes)} livres")
        return ws

_livres_cache = {"t": 0.0, "livres": []}

def get_livres(maxi_age: float = 60.0) -> list:
    """[{'Titre','Auteur','Editeur','Langue'}] depuis la feuille (mémorisé 60 s). Lignes sans titre ignorées."""
    if time.time() - _livres_cache["t"] > maxi_age:
        lignes = init_livres_sheet().get_all_records()
        _livres_cache.update(t=time.time(), livres=[
            {k: _txt(r.get(k)) for k in LIVRES_COLONNES} for r in lignes if _txt(r.get("Titre"))])
    return _livres_cache["livres"]

def _choisir_livres(question: str, livres: list) -> list:
    """Un appel Gemini : au plus 5 livres DE LA LISTE utiles pour la question, chacun avec une phrase.
    -> [{'titre','auteur','raison'}] ; liste vide s'il n'y a rien d'utile. Jamais de livre hors liste."""
    if not livres or not _txt(question):
        return []
    catalogue = "\n".join(f"{i} | {l['Titre']} | {l['Auteur']} | {l['Editeur']}" for i, l in enumerate(livres, 1))
    prompt = (
        "Tu aides à retrouver, dans la bibliothèque personnelle d'une personne, les livres qui peuvent répondre à sa question.\n"
        f"Question : {json.dumps(_txt(question)[:300], ensure_ascii=False)}\n\n"
        "Bibliothèque (format : numéro | titre | auteur | éditeur) :\n" + catalogue + "\n\n"
        f"RÈGLES : choisis AU PLUS {LIVRES_MAX} livres de CETTE liste, jamais un livre qui n'y figure pas. "
        "Base-toi uniquement sur le titre et l'auteur. Ne cite aucun chapitre, aucune page, aucun passage. "
        "Pour chaque livre, UNE phrase en français qui explique pourquoi il peut aider. "
        "S'il n'y a aucun livre vraiment utile, renvoie une liste vide : ne force jamais un choix.\n"
        "Réponds UNIQUEMENT avec du JSON : [{\"numero\": 3, \"raison\": \"…\"}] (ou [] si aucun).")
    reponse = client_gemini.models.generate_content(model=GEMINI_MODEL, contents=prompt)
    brut = _parser_json_gemini(reponse.text or "[]")
    if isinstance(brut, dict):
        brut = next((v for v in brut.values() if isinstance(v, list)), [])
    out, vus = [], set()
    for it in brut if isinstance(brut, list) else []:
        if not isinstance(it, dict):
            continue
        try:
            n = int(float(it.get("numero", it.get("n", it.get("id")))))
        except (TypeError, ValueError):
            continue
        raison = re.sub(r"\s+", " ", _txt(it.get("raison", it.get("reason", ""))))
        if not (1 <= n <= len(livres)) or n in vus or not raison:
            continue
        vus.add(n)
        l = livres[n - 1]
        out.append({"titre": l["Titre"], "auteur": l["Auteur"], "raison": raison})
        if len(out) >= LIVRES_MAX:
            break
    return out

@flask_app.route("/api/livres")
def api_livres():
    """Bloc « Tes livres » de Chercher : ?q=question -> {"livres": [{titre, auteur, raison}]} (vide si rien d'utile)."""
    q = _txt(request.args.get("q"))
    try:
        livres = get_livres()
        if not q or not livres:
            return jsonify({"success": True, "livres": []})
        _resoudre_modele_gemini()
        return jsonify({"success": True, "livres": _choisir_livres(q, livres)})
    except Exception as e:
        print(f"❌ /api/livres\n{traceback.format_exc()}")
        return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

@flask_app.route("/api/carte")
def api_carte():
    try:
        return jsonify({"success": True, **charger_carte()})
    except Exception as e:
        print(f"❌ /api/carte\n{traceback.format_exc()}")
        return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port, debug=False)

# ── Outils texte ──────────────────────────────────────────────────────────────

async def lire_isbn_gemini(image_bytes: bytes) -> str | None:
    """Utilise Gemini Vision pour lire l'ISBN depuis une photo de code-barres."""
    prompt = (
        "Regarde cette image. Si elle contient un code-barres de livre (ISBN), "
        "lis le numéro et réponds UNIQUEMENT avec les chiffres bruts sans espace ni tiret "
        "(exemple : 9782070368228). "
        "Si aucun code-barres ISBN n'est visible, réponds UNIQUEMENT : NONE"
    )
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                client_gemini.models.generate_content,
                model=GEMINI_MODEL,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                    prompt,
                ],
            ),
            timeout=30,
        )
        isbn = re.sub(r"[\s\-]", "", response.text.strip())
        if re.match(r"^97[89]\d{10}$", isbn):  # ISBN-13
            return isbn
        if re.match(r"^\d{9}[\dX]$", isbn):    # ISBN-10
            return isbn
        return None
    except (asyncio.TimeoutError, Exception):
        return None

def google_books(isbn: str) -> dict | None:
    """Interroge l'API Google Books. Retourne dict(titre, auteur, description, lien) ou None."""
    url = "https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode({"q": f"isbn:{isbn}"})
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, Exception):
        return None
    if not data.get("totalItems") or not data.get("items"):
        return None
    info = data["items"][0].get("volumeInfo", {})
    auteurs = info.get("authors") or []
    auteur = ", ".join(auteurs) if auteurs else ""
    description = re.sub(r"<[^>]+>", "", info.get("description") or "")
    if len(description) > 350:
        description = description[:347] + "…"
    lien = info.get("canonicalVolumeLink") or info.get("infoLink") or ""
    return {
        "titre": info.get("title") or "",
        "auteur": auteur,
        "description": description,
        "lien": lien,
    }

def cap(s: str) -> str:
    """Capitalise la première lettre d'une chaîne."""
    if not s:
        return s
    return s[0].upper() + s[1:]

def normaliser_source(source: str, notes: list) -> str:
    """Retourne la source existante la plus proche si similarité >= 0.65."""
    if not source or not notes:
        return source
    sources_existantes = list({n.get("Source", "") for n in notes if n.get("Source")})
    if not sources_existantes:
        return source
    meilleur_score = 0.0
    meilleure_source = source
    source_lower = source.lower()
    for s in sources_existantes:
        score = difflib.SequenceMatcher(None, source_lower, s.lower()).ratio()
        if score > meilleur_score:
            meilleur_score = score
            meilleure_source = s
    return meilleure_source if meilleur_score >= 0.65 else source

def contient_arabe(texte: str) -> bool:
    return bool(re.search(r'[\u0600-\u06FF]', texte))

def extraire_lien(texte: str):
    liens = re.findall(r'https?://\S+', texte)
    lien = liens[0] if liens else ""
    propre = re.sub(r'https?://\S+', '', texte).strip()
    return propre, lien

def capitaliser(s: str) -> str:
    """Met la première lettre en majuscule, laisse le reste intact."""
    if not s:
        return s
    return s[0].upper() + s[1:]

def trouver_source_similaire(source_candidate: str, seuil: float = 0.65) -> str | None:
    """Cherche une source existante similaire via fuzzy matching.

    Combine ratio séquentiel (difflib) et chevauchement de mots-clés pour
    gérer les variantes comme 'le livre capitalisme' → 'Livre : Le Capital de Karl Marx'.
    Retourne la source existante si le score dépasse le seuil, sinon None.
    """
    if not source_candidate:
        return None
    notes = get_all_notes()
    sources_existantes = list({
        n.get("Source", "").strip()
        for n in notes
        if n.get("Source", "").strip()
    })
    if not sources_existantes:
        return None

    cand = source_candidate.lower().strip()
    cand_type = cand.split(":")[0].strip() if ":" in cand else ""
    cand_mots = set(re.findall(r'\w{4,}', cand))

    meilleur_score = 0.0
    meilleure_source = None

    for src in sources_existantes:
        src_norm = src.lower().strip()
        score = difflib.SequenceMatcher(None, cand, src_norm).ratio()

        src_type = src_norm.split(":")[0].strip() if ":" in src_norm else ""
        src_mots = set(re.findall(r'\w{4,}', src_norm))

        # Chevauchement : "capitalisme" contient "capital" → match partiel
        overlap = any(cm in sm or sm in cm for cm in cand_mots for sm in src_mots)

        if cand_type and src_type and cand_type == src_type and overlap:
            score = max(score, 0.72)  # même type + mot-clé commun = signal fort
        elif overlap:
            score = max(score, 0.55)

        if score > meilleur_score:
            meilleur_score = score
            meilleure_source = src

    return meilleure_source if meilleur_score >= seuil else None

# ── Gemini ────────────────────────────────────────────────────────────────────

async def transcrire(file_path: str) -> str:
    with open(file_path, "rb") as f:
        audio_data = f.read()
    response = await asyncio.wait_for(
        asyncio.to_thread(
            client_gemini.models.generate_content,
            model=GEMINI_MODEL,
            contents=[
                types.Part.from_bytes(data=audio_data, mime_type="audio/ogg"),
                "Transcris exactement ce message vocal en gardant la langue originale "
                "(français, arabe, dialecte tunisien, anglais…). "
                "Réponds uniquement avec la transcription, sans aucun texte autour. "
                "Si le texte transcrit contient des mots arabes, ajoute les voyelles (tashkeel / harakat) "
                "sur les mots principaux pour faciliter la lecture et la prononciation."
            ]
        ),
        timeout=30,
    )
    return response.text.strip()

async def detecter_intention(texte: str) -> dict:
    prompt = (
        "Analyse ce texte et détermine l'intention. Réponds UNIQUEMENT en JSON valide :\n\n"
        '{"type":"note|recherche|afficher|modifier|modifier_champ|supprimer|doute",'
        '"mot_cle":"sujet mentionné ou null","champ":"theme|source|reference|donnee|explication|lien ou null",'
        '"nouvelle_valeur":"nouvelle valeur si précisée ou null"}\n\n'
        "- 'note': information à sauvegarder\n"
        "- 'recherche': cherche/trouve/search/ابحث\n"
        "- 'afficher': montre/affiche/dernières notes\n"
        "- 'modifier': modifie/change/corrige/عدل\n"
        "- 'modifier_champ': modifie un champ précis avec nouvelle valeur\n"
        "- 'supprimer': supprime/efface/احذف\n"
        "- 'doute': impossible de déterminer\n\n"
        f"Texte : {texte}"
    )
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(client_gemini.models.generate_content, model=GEMINI_MODEL, contents=prompt),
            timeout=30,
        )
        match = re.search(r"\{.*\}", response.text.strip(), re.DOTALL)
        if match:
            return json.loads(match.group())
    except (asyncio.TimeoutError, Exception):
        pass
    return {"type": "note", "mot_cle": None, "champ": None, "nouvelle_valeur": None}

async def structurer(texte: str) -> dict:
    themes_str = ", ".join(THEMES_PRINCIPAUX)
    est_arabe = contient_arabe(texte)
    regle_arabe = """
REGLE CRITIQUE si texte en arabe :
- donnee = le mot ou citation EN ARABE original (script arabe uniquement, PAS de translittération)
- Ajoute les tashkeel (harakat) sur les mots arabes dans donnee pour indiquer la prononciation correcte
- Ne JAMAIS traduire dans donnee
- traduction_fr = traduction francaise complete et obligatoire
""" if est_arabe else ""

    prompt = f"""Tu es un assistant de prise de notes expert. Analyse ce texte et retourne UNIQUEMENT un JSON valide.
{regle_arabe}
{{"theme": "theme parmi : {themes_str}. Sinon cree un theme en francais",
  "source": "combine type ET nom. Ex: Livre : Atomic Habits, Podcast : Huberman, Verset : Sourate Al-Baqara, Reflexion personnelle. null si absent.",
  "reference": "page, timestamp, sourate/verset, chapitre. null si absent",
  "donnee": "si arabe: le mot/citation exactement en script arabe avec tashkeel. sinon: concept dans la langue du texte",
  "explication": "contexte ou definition. null si absent",
  "traduction_fr": "si arabe: traduction francaise complete obligatoire. sinon: null"
}}

Regles:
- La personne dicte librement, deduis intelligemment
- dans le livre X = source Livre : X
- Ne pas dupliquer donnee et explication
- Si aucune source = null

Texte : {texte}"""
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(client_gemini.models.generate_content, model=GEMINI_MODEL, contents=prompt),
            timeout=30,
        )
        match = re.search(r"\{.*\}", response.text.strip(), re.DOTALL)
        if match:
            return json.loads(match.group())
    except (asyncio.TimeoutError, Exception):
        pass
    return {"theme": "Autre", "source": None, "reference": None,
            "donnee": texte, "explication": None, "traduction_fr": None}

async def traduire_fr(texte: str) -> str:
    if not texte:
        return ""
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                client_gemini.models.generate_content,
                model=GEMINI_MODEL,
                contents=f"Traduis ce texte en français. Réponds uniquement avec la traduction :\n\n{texte}"
            ),
            timeout=30,
        )
        return response.text.strip()
    except asyncio.TimeoutError:
        raise
    except Exception:
        return ""

# ── Formatage Telegram ────────────────────────────────────────────────────────

def formater(note: dict) -> str:
    champs = [
        ("🎯", "theme", "Thème"), ("📚", "source", "Source"), ("📍", "reference", "Référence"),
        ("💡", "donnee", "Donnée"), ("💬", "explication", "Explication"),
        ("🇫🇷", "traduction_fr", "Traduction FR"), ("🔗", "lien", "Lien"),
    ]
    lignes = []
    for emoji, cle, label in champs:
        val = note.get(cle) or note.get(label)
        if val:
            lignes.append(f"{emoji} *{label} :* {val}")
    return "\n".join(lignes)

# ── Traitement ────────────────────────────────────────────────────────────────

async def traiter_note(update: Update, context, texte_brut: str):
    texte, lien = extraire_lien(texte_brut)
    msg = await update.message.reply_text("✨ Analyse en cours…")
    data = await structurer(texte)
    traduction = data.get("traduction_fr") or ""
    if not traduction and contient_arabe(texte):
        await msg.edit_text("🔄 Traduction en cours…")
        parties = [p for p in [data.get("donnee"), data.get("explication")] if p]
        try:
            traduction = await traduire_fr(" — ".join(parties))
        except asyncio.TimeoutError:
            await msg.edit_text("⚠️ Traduction indisponible (timeout), note sauvegardée sans traduction…")
    note = {
        "theme": cap(data.get("theme") or "Autre"),
        "source": cap(data.get("source") or ""),
        "reference": str(data.get("reference")) if data.get("reference") else "",
        "donnee": cap(data.get("donnee") or texte),
        "explication": cap(data.get("explication") or ""),
        "traduction_fr": traduction,
        "lien": lien or "",
        "notes_liees": "",
    }
    source_originale = note["source"]
    if note["source"]:
        note["source"] = normaliser_source(note["source"], get_all_notes())
    if not note["source"]:
        note_id = str(update.message.message_id)
        notes_en_attente[note_id] = note
        await msg.edit_text(
            f"ℹ️ Aucune source détectée.\n\n{formater(note)}\n\nClasser sans source ?",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Sauvegarder", callback_data=f"save|{note_id}"),
                InlineKeyboardButton("❌ Annuler", callback_data=f"cancel|{note_id}"),
            ]])
        )
        return

    save_to_sheet(note)
    if note["theme"] == "Référence":
        context.user_data["last_ref_donnee"] = note["donnee"]
    extra = (
        f"\n\n💡 Source reconnue : _{note['source']}_"
        if note["source"] and source_originale and note["source"].lower() != source_originale.lower()
        else ""
    )
    await msg.edit_text(f"✅ *Sauvegardée !*\n\n{formater(note)}{extra}", parse_mode="Markdown")

async def traiter_commande(update, context, intention, texte):
    t = intention.get("type")
    mot = intention.get("mot_cle") or ""
    champ = intention.get("champ")
    valeur = intention.get("nouvelle_valeur")

    if t == "afficher":
        notes = get_all_notes()
        if not notes:
            await update.message.reply_text("Aucune note pour l'instant.")
            return
        await update.message.reply_text("📋 Tes 5 dernières notes :")
        for note in notes[-5:][::-1]:
            await update.message.reply_text(formater(note), parse_mode="Markdown")

    elif t == "recherche":
        if not mot:
            await update.message.reply_text("Je n'ai pas compris le mot à chercher.")
            return
        resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if mot.lower() in str(n).lower()]
        if not resultats:
            await update.message.reply_text(f"🔍 Aucun résultat pour « {mot} ».")
            return
        await update.message.reply_text(f"🔍 {len(resultats)} résultat(s) pour « {mot} » :")
        for _, note in resultats[-5:]:
            await update.message.reply_text(formater(note), parse_mode="Markdown")

    elif t == "modifier_champ" and mot and champ and valeur:
        resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if mot.lower() in str(n).lower()]
        if not resultats:
            await update.message.reply_text(f"Aucune note trouvée pour « {mot} ».")
            return
        row, note = resultats[0]
        note_modif = {
            "theme": note.get("Thème", ""), "source": note.get("Source", ""),
            "reference": note.get("Référence", ""), "donnee": note.get("Donnée", ""),
            "explication": note.get("Explication", ""), "traduction_fr": note.get("Traduction FR", ""),
            "lien": note.get("Lien", ""), "notes_liees": note.get("Notes liées", ""),
        }
        note_modif[champ] = valeur
        update_row(row, note_modif)
        await update.message.reply_text(f"✅ *Mis à jour !*\n\n{formater(note_modif)}", parse_mode="Markdown")

    elif t == "modifier":
        if not mot:
            await update.message.reply_text("Précise quelle note modifier.")
            return
        resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if mot.lower() in str(n).lower()]
        if not resultats:
            await update.message.reply_text(f"Aucune note trouvée pour « {mot} ».")
            return
        row, note = resultats[0]
        context.user_data["row"] = row
        context.user_data["note"] = note
        await update.message.reply_text(
            f"📝 Note trouvée :\n\n{formater(note)}\n\nDicte la version corrigée :",
            parse_mode="Markdown",
        )
        return ATTENTE_CORRECTION

    elif t == "supprimer":
        if not mot:
            await update.message.reply_text("Précise quelle note supprimer.")
            return
        resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if mot.lower() in str(n).lower()]
        if not resultats:
            await update.message.reply_text(f"Aucune note trouvée pour « {mot} ».")
            return
        row, note = resultats[0]
        note_id = f"del_{row}"
        notes_en_attente[note_id] = {"row": row}
        await update.message.reply_text(
            f"🗑️ Supprimer cette note ?\n\n{formater(note)}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Oui", callback_data=f"delete|{note_id}"),
                InlineKeyboardButton("❌ Non", callback_data=f"cancel|{note_id}"),
            ]])
        )

    elif t == "doute":
        note_id = str(update.message.message_id)
        notes_en_attente[note_id] = {"texte": texte}
        await update.message.reply_text(
            "🤔 C'est une nouvelle note ou une commande ?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("📝 Nouvelle note", callback_data=f"note|{note_id}"),
                InlineKeyboardButton("⚙️ Commande", callback_data=f"cmd|{note_id}"),
            ]])
        )

async def ajouter_lien_reference(update, context, url: str):
    """Cherche la dernière note Référence sans lien et y ajoute l'URL."""
    pending_donnee = context.user_data.pop("last_ref_donnee", None)
    notes = get_all_notes()
    target_row = None
    target_donnee = None
    # Priorité : note dont on connaît le titre exact
    if pending_donnee:
        for i in range(len(notes) - 1, -1, -1):
            if notes[i].get("Donnée") == pending_donnee:
                target_row, target_donnee = i + 2, pending_donnee
                break
    # Fallback : dernière Référence sans lien
    if target_row is None:
        for i in range(len(notes) - 1, -1, -1):
            n = notes[i]
            if n.get("Thème") == "Référence" and not n.get("Lien"):
                target_row, target_donnee = i + 2, n.get("Donnée", "")
                break
    if target_row is None:
        await update.message.reply_text("Aucune référence sans lien trouvée.")
        return
    n = notes[target_row - 2]
    update_row(target_row, {
        "theme": n.get("Thème", ""), "source": n.get("Source", ""),
        "reference": n.get("Référence", ""), "donnee": n.get("Donnée", ""),
        "explication": n.get("Explication", ""), "traduction_fr": n.get("Traduction FR", ""),
        "lien": url, "notes_liees": n.get("Notes liées", ""),
    })
    await update.message.reply_text(
        f"🔗 Lien ajouté à *{target_donnee}* !\n{url}", parse_mode="Markdown"
    )

async def handler_principal(update, context, texte):
    intention = await detecter_intention(texte)
    if intention.get("type") == "note":
        await traiter_note(update, context, texte)
    else:
        await traiter_commande(update, context, intention, texte)

# ── Commandes Telegram ────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📚 *Bot de Notes*\n\n"
        "Envoie un *vocal* ou *texte* — je détecte si c'est une note ou une commande\\.\n\n"
        "*Commandes vocales :*\n"
        "• _\"Cherche mes notes sur la philosophie\"_\n"
        "• _\"Montre mes dernières notes\"_\n"
        "• _\"Modifie la note sur les habitudes\"_\n"
        "• _\"Supprime la note sur le stoïcisme\"_\n\n"
        "📷 *Photo d'un livre ou document* → envoie la photo directement, j'extrais et structure la note automatiquement\\. Tu peux aussi envoyer une photo depuis ta galerie\\.\n\n"
        "*Commandes texte :*\n"
        "/notes — 5 dernières notes\n"
        "/chercher \\[mot\\] — rechercher\n"
        "/modifier \\[mot\\] — modifier\n"
        "/supprimer \\[mot\\] — supprimer\n"
        "/export — PDF via Telegram",
        parse_mode="MarkdownV2",
    )

async def cmd_vocal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🎙️ Transcription en cours…")
    voice = update.message.voice
    fich = await context.bot.get_file(voice.file_id)
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        await fich.download_to_drive(tmp.name)
        path = tmp.name
    try:
        texte = await transcrire(path)
    except asyncio.TimeoutError:
        await msg.edit_text("⏱️ Transcription trop longue (> 30 s). Réessaie avec un message plus court.")
        return
    except Exception:
        await msg.edit_text("❌ Erreur lors de la transcription. Réessaie.")
        return
    finally:
        os.unlink(path)
    await msg.edit_text(f"🗣️ _{texte}_", parse_mode="Markdown")
    await handler_principal(update, context, texte)

async def cmd_texte(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texte = (update.message.text or "").strip()
    if re.match(r'^https?://\S+$', texte) and context.user_data.get("last_ref_donnee"):
        await ajouter_lien_reference(update, context, texte)
        return
    await handler_principal(update, context, texte)

async def cmd_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("📸 Analyse en cours…")
    photo = update.message.photo[-1]
    fich = await context.bot.get_file(photo.file_id)
    img_bytes = bytes(await fich.download_as_bytearray())
    d = await _pipeline_photo(img_bytes, "image/jpeg")
    if not d["success"]:
        await msg.edit_text(d["error"])
        return
    n = d["note_raw"]
    note = {"theme": n["Thème"], "source": n["Source"], "reference": n["Référence"],
            "donnee": n["Donnée"], "explication": n["Explication"],
            "traduction_fr": n["Traduction FR"], "lien": n["Lien"]}
    if n["Thème"] == "Référence":
        context.user_data["last_ref_donnee"] = n["Donnée"]
    texte_complet = d.get("texte_original") or ""
    extrait = f"\n\n📄 *Texte extrait :*\n\"{texte_complet[:400]}{'…' if len(texte_complet) > 400 else ''}\"" if texte_complet else ""
    await msg.edit_text(f"✅ *Note sauvegardée !*\n\n{formater(note)}{extrait}", parse_mode="Markdown")

async def cmd_notes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    notes = get_all_notes()
    if not notes:
        await update.message.reply_text("Aucune note pour l'instant.")
        return
    for note in notes[-5:][::-1]:
        await update.message.reply_text(formater(note), parse_mode="Markdown")

async def cmd_chercher(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage : /chercher mot-clé")
        return
    q = " ".join(context.args).lower()
    resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if q in str(n).lower()]
    if not resultats:
        await update.message.reply_text(f"Aucun résultat pour « {q} ».")
        return
    await update.message.reply_text(f"🔍 {len(resultats)} résultat(s) :")
    for _, note in resultats[-5:]:
        await update.message.reply_text(formater(note), parse_mode="Markdown")

async def cmd_modifier(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage : /modifier mot-clé")
        return
    q = " ".join(context.args).lower()
    resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if q in str(n).lower()]
    if not resultats:
        await update.message.reply_text(f"Aucun résultat pour « {q} ».")
        return
    row, note = resultats[0]
    context.user_data["row"] = row
    context.user_data["note"] = note
    await update.message.reply_text(
        f"📝 Note trouvée :\n\n{formater(note)}\n\nDicte la version corrigée :",
        parse_mode="Markdown",
    )
    return ATTENTE_CORRECTION

async def recevoir_correction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texte, lien = extraire_lien(update.message.text)
    row = context.user_data.get("row")
    ancien_lien = context.user_data.get("note", {}).get("Lien", "")
    msg = await update.message.reply_text("✨ Restructuration en cours…")
    data = await structurer(texte)
    traduction = data.get("traduction_fr") or ""
    if not traduction and contient_arabe(texte):
        parties = [p for p in [data.get("donnee"), data.get("explication")] if p]
        try:
            traduction = await traduire_fr(" — ".join(parties))
        except asyncio.TimeoutError:
            await msg.edit_text("⚠️ Traduction indisponible (timeout), note sauvegardée sans traduction…")
    note = {
        "theme": cap(data.get("theme") or "Autre"),
        "source": cap(data.get("source") or ""),
        "reference": str(data.get("reference")) if data.get("reference") else "",
        "donnee": cap(data.get("donnee") or texte),
        "explication": cap(data.get("explication") or ""),
        "traduction_fr": traduction,
        "lien": lien or ancien_lien,
        "notes_liees": context.user_data.get("note", {}).get("Notes liées", ""),
    }
    source_originale = note["source"]
    if note["source"]:
        note["source"] = normaliser_source(note["source"], get_all_notes())
    update_row(row, note)
    extra = (
        f"\n\n💡 Source reconnue : _{note['source']}_"
        if note["source"] and source_originale and note["source"].lower() != source_originale.lower()
        else ""
    )
    await msg.edit_text(f"✅ *Note modifiée !*\n\n{formater(note)}{extra}", parse_mode="Markdown")
    return ConversationHandler.END

async def cmd_supprimer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage : /supprimer mot-clé")
        return
    q = " ".join(context.args).lower()
    resultats = [(i+2, n) for i, n in enumerate(get_all_notes()) if q in str(n).lower()]
    if not resultats:
        await update.message.reply_text(f"Aucun résultat pour « {q} ».")
        return
    row, note = resultats[0]
    note_id = f"del_{row}"
    notes_en_attente[note_id] = {"row": row}
    await update.message.reply_text(
        f"🗑️ Supprimer cette note ?\n\n{formater(note)}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Oui", callback_data=f"delete|{note_id}"),
            InlineKeyboardButton("❌ Non", callback_data=f"cancel|{note_id}"),
        ]])
    )

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("❌ Modification annulée.")
    return ConversationHandler.END

async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    notes = get_all_notes()
    if not notes:
        await update.message.reply_text("Aucune note à exporter.")
        return
    msg = await update.message.reply_text("📄 Génération du PDF…")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        path = tmp.name
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle("c", parent=styles["Normal"], fontSize=7, leading=10)
    head_style = ParagraphStyle("h", parent=styles["Normal"], fontSize=7, leading=10,
                                 textColor=colors.white, fontName="Helvetica-Bold")
    doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=1.5*cm, rightMargin=1.5*cm,
                            topMargin=2*cm, bottomMargin=2*cm)
    story = [Paragraph("Mes Notes", styles["Title"]), Spacer(1, 0.5*cm)]
    entete = [Paragraph(c, head_style) for c in COLONNES]
    donnees = [entete] + [[Paragraph(str(n.get(c) or ""), cell_style) for c in COLONNES] for n in notes]
    largeurs = [2.5*cm, 3.5*cm, 2*cm, 4*cm, 4*cm, 2.5*cm, 1.5*cm]
    table = Table(donnees, colWidths=largeurs, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#3C3489")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F4F4F8")]),
        ("GRID", (0,0), (-1,-1), 0.3, colors.HexColor("#CCCCCC")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("TOPPADDING", (0,0), (-1,-1), 4), ("BOTTOMPADDING", (0,0), (-1,-1), 4),
        ("LEFTPADDING", (0,0), (-1,-1), 4),
    ]))
    story.append(table)
    doc.build(story)
    await msg.edit_text(f"✅ {len(notes)} note(s) exportées !")
    try:
        with open(path, "rb") as f:
            await update.message.reply_document(f, filename="mes_notes.pdf")
    finally:
        os.unlink(path)

async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data
    if data.startswith("save|"):
        note_id = data[5:]
        note = notes_en_attente.pop(note_id, None)
        if note:
            save_to_sheet(note)
            if note.get("theme") == "Référence":
                context.user_data["last_ref_donnee"] = note.get("donnee", "")
            await q.edit_message_text(f"✅ *Sauvegardée !*\n\n{formater(note)}", parse_mode="Markdown")
        else:
            await q.edit_message_text("❌ Note expirée, renvoie-la.")
    elif data.startswith("note|"):
        note_id = data[5:]
        info = notes_en_attente.pop(note_id, None)
        if info and "texte" in info:
            await traiter_note(update, context, info["texte"])
    elif data.startswith("cmd|"):
        note_id = data[4:]
        info = notes_en_attente.pop(note_id, None)
        if info and "texte" in info:
            intention = await detecter_intention(info["texte"])
            await traiter_commande(update, context, intention, info["texte"])
    elif data.startswith("delete|"):
        note_id = data[7:]
        info = notes_en_attente.pop(note_id, None)
        if info:
            delete_row(info["row"])
            await q.edit_message_text("🗑️ Note supprimée.")
        else:
            await q.edit_message_text("❌ Note introuvable.")
    elif data.startswith("cancel|"):
        notes_en_attente.pop(data[7:], None)
        await q.edit_message_text("❌ Annulé.")

# ── Lancement ─────────────────────────────────────────────────────────────────

def main():
    threading.Thread(target=_resoudre_modele_gemini, daemon=True).start()
    def _preparer_livres():
        try:
            init_livres_sheet()
        except Exception as e:
            print(f"⚠️ feuille Livres : {type(e).__name__}: {e}")
    threading.Thread(target=_preparer_livres, daemon=True).start()
    t = threading.Thread(target=run_flask, daemon=True)
    t.start()
    app = Application.builder().token(os.environ["TELEGRAM_TOKEN"]).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("modifier", cmd_modifier)],
        states={ATTENTE_CORRECTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, recevoir_correction)]},
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("notes", cmd_notes))
    app.add_handler(CommandHandler("chercher", cmd_chercher))
    app.add_handler(CommandHandler("supprimer", cmd_supprimer))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.VOICE, cmd_vocal))
    app.add_handler(MessageHandler(filters.PHOTO, cmd_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, cmd_texte))
    print("✅ Bot + Interface web démarrés.")
    app.run_polling()

if __name__ == "__main__":
    main()
