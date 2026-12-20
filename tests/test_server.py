"""Test di mcp-task-manager.

Tre livelli:
  1. funzioni dei tool chiamate direttamente, su un database temporaneo;
  2. validazione degli input (modelli Pydantic);
  3. percorso reale di chiamata MCP (elenco dei tool e call_tool) e percorso del DB.

Nessun test tocca il file tasks.db del progetto.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

import server
from server import (
    CreaTaskInput,
    ElencaTasksInput,
    PianificaSprintInput,
    TaskIdInput,
    chiudi_task,
    crea_task,
    elenca_tasks,
    elimina_task,
    pianifica_sprint,
    riepilogo_tasks,
)

RADICE = Path(__file__).resolve().parent.parent


def esegui(coro):
    return asyncio.run(coro)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """Database SQLite temporaneo, già inizializzato."""
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "test.db"))
    server._init_db()
    return tmp_path / "test.db"


def nuovo(titolo="Scrivere i test", **extra):
    return json.loads(esegui(crea_task(CreaTaskInput(titolo=titolo, **extra))))


# ── 1. Tool ────────────────────────────────────────────────────


def test_crea_task_applica_i_valori_predefiniti(db):
    t = nuovo()
    assert t["id"] == 1
    assert t["titolo"] == "Scrivere i test"
    assert t["descrizione"] == ""
    assert t["priorita"] == "media"
    assert t["stato"] == "aperto"
    assert t["completato"] is None
    assert t["creato"].endswith("+00:00")  # data in UTC


def test_crea_task_conserva_accenti_e_priorita(db):
    t = nuovo("Perché è già così", descrizione="Città, più", priorita="alta")
    assert t["titolo"] == "Perché è già così"
    assert t["descrizione"] == "Città, più"
    assert t["priorita"] == "alta"


def test_elenca_tasks_filtra_per_stato(db):
    nuovo("uno")
    nuovo("due")
    esegui(chiudi_task(TaskIdInput(task_id=1)))

    def elenco(stato):
        return json.loads(esegui(elenca_tasks(ElencaTasksInput(stato=stato))))

    assert elenco("aperto")["totale"] == 1
    assert elenco("aperto")["tasks"][0]["titolo"] == "due"
    assert elenco("chiuso")["tasks"][0]["titolo"] == "uno"
    assert elenco("tutti")["totale"] == 2


def test_elenca_tasks_usa_per_default_i_task_aperti(db):
    nuovo("uno")
    esegui(chiudi_task(TaskIdInput(task_id=1)))
    nuovo("due")
    r = json.loads(esegui(elenca_tasks(ElencaTasksInput())))
    assert [t["titolo"] for t in r["tasks"]] == ["due"]


def test_chiudi_task_imposta_stato_e_data(db):
    nuovo()
    t = json.loads(esegui(chiudi_task(TaskIdInput(task_id=1))))
    assert t["stato"] == "chiuso"
    assert t["completato"] is not None


def test_chiudi_task_e_idempotente(db):
    nuovo()
    esegui(chiudi_task(TaskIdInput(task_id=1)))
    t = json.loads(esegui(chiudi_task(TaskIdInput(task_id=1))))
    assert t["stato"] == "chiuso"


def test_chiudi_task_inesistente_solleva_errore(db):
    with pytest.raises(ValueError, match="Nessun task con id 99"):
        esegui(chiudi_task(TaskIdInput(task_id=99)))


def test_elimina_task_riporta_i_rimanenti(db):
    nuovo("uno")
    nuovo("due")
    r = json.loads(esegui(elimina_task(TaskIdInput(task_id=1))))
    assert r == {"eliminato": 1, "rimanenti": 1}


def test_elimina_task_inesistente_solleva_errore(db):
    with pytest.raises(ValueError, match="non trovato"):
        esegui(elimina_task(TaskIdInput(task_id=7)))


def test_gli_id_non_vengono_riutilizzati_dopo_una_eliminazione(db):
    nuovo("uno")
    nuovo("due")
    esegui(elimina_task(TaskIdInput(task_id=2)))
    assert nuovo("tre")["id"] == 3


def test_i_dati_sopravvivono_a_una_nuova_inizializzazione(db):
    nuovo("persistente")
    server._init_db()  # come un riavvio del server
    r = json.loads(esegui(elenca_tasks(ElencaTasksInput(stato="tutti"))))
    assert [t["titolo"] for t in r["tasks"]] == ["persistente"]


# ── Resource e prompt ──────────────────────────────────────────


def test_riepilogo_conta_aperti_e_chiusi(db):
    nuovo("uno")
    nuovo("due")
    nuovo("tre")
    esegui(chiudi_task(TaskIdInput(task_id=2)))
    r = json.loads(esegui(riepilogo_tasks()))
    assert (r["totale"], r["aperti"], r["chiusi"]) == (3, 2, 1)
    assert len(r["tasks"]) == 3


def test_riepilogo_a_database_vuoto(db):
    r = json.loads(esegui(riepilogo_tasks()))
    assert (r["totale"], r["aperti"], r["chiusi"]) == (0, 0, 0)


def test_prompt_sprint_contiene_team_durata_e_solo_i_task_aperti(db):
    nuovo("da fare")
    nuovo("già fatto")
    esegui(chiudi_task(TaskIdInput(task_id=2)))
    testo = esegui(pianifica_sprint(PianificaSprintInput(team="Alfa", durata_giorni=10)))
    assert "'Alfa'" in testo
    assert "10 giorni" in testo
    assert "da fare" in testo
    assert "già fatto" not in testo


# ── 2. Validazione degli input ─────────────────────────────────


@pytest.mark.parametrize(
    "dati",
    [
        {"titolo": ""},
        {"titolo": "   "},  # solo spazi: dopo lo strip è vuoto
        {"titolo": "x" * 201},
        {"titolo": "ok", "descrizione": "x" * 2001},
        {"titolo": "ok", "priorita": "urgente"},
        {"titolo": "ok", "campo_inventato": 1},
    ],
)
def test_crea_task_rifiuta_input_non_validi(dati):
    with pytest.raises(ValidationError):
        CreaTaskInput(**dati)


def test_titolo_viene_ripulito_dagli_spazi():
    assert CreaTaskInput(titolo="  ciao  ").titolo == "ciao"


@pytest.mark.parametrize("task_id", [0, -1])
def test_task_id_deve_essere_positivo(task_id):
    with pytest.raises(ValidationError):
        TaskIdInput(task_id=task_id)


def test_stato_di_filtro_non_valido():
    with pytest.raises(ValidationError):
        ElencaTasksInput(stato="sospeso")


@pytest.mark.parametrize("giorni", [0, 91])
def test_durata_sprint_fuori_intervallo(giorni):
    with pytest.raises(ValidationError):
        PianificaSprintInput(team="Alfa", durata_giorni=giorni)


# ── 3. Percorso reale di chiamata MCP e percorso del DB ────────


def test_il_server_espone_i_quattro_tool_attesi():
    nomi = {t.name for t in esegui(server.mcp.list_tools())}
    assert nomi == {"crea_task", "elenca_tasks", "chiudi_task", "elimina_task"}


def test_i_tool_dichiarano_le_annotazioni_mcp():
    tool = {t.name: t for t in esegui(server.mcp.list_tools())}
    assert tool["elenca_tasks"].annotations.readOnlyHint is True
    assert tool["elimina_task"].annotations.destructiveHint is True
    assert tool["crea_task"].annotations.readOnlyHint is False


def test_call_tool_attraversa_validazione_e_database(db):
    esegui(server.mcp.call_tool("crea_task", {"params": {"titolo": "via MCP"}}))
    r = json.loads(esegui(elenca_tasks(ElencaTasksInput())))
    assert [t["titolo"] for t in r["tasks"]] == ["via MCP"]


def test_call_tool_rifiuta_parametri_non_validi(db):
    with pytest.raises(Exception):
        esegui(server.mcp.call_tool("crea_task", {"params": {"titolo": ""}}))


def _db_path_in_processo_nuovo(tmp_path, **env_extra):
    env = {k: v for k, v in os.environ.items() if k != "TASK_MANAGER_DB"}
    env["PYTHONPATH"] = str(RADICE)
    env.update(env_extra)
    out = subprocess.run(
        [sys.executable, "-c", "import server; print(server.DB_PATH)"],
        cwd=tmp_path,  # cartella corrente diversa da quella del progetto
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_percorso_db_predefinito_non_dipende_dalla_cartella_corrente(tmp_path):
    percorso = Path(_db_path_in_processo_nuovo(tmp_path))
    assert percorso.is_absolute()
    assert percorso == RADICE / "tasks.db"


def test_percorso_db_configurabile_con_variabile_di_ambiente(tmp_path):
    voluto = str(tmp_path / "altro.db")
    assert _db_path_in_processo_nuovo(tmp_path, TASK_MANAGER_DB=voluto) == voluto
