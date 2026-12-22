"""Ontology projection: curated map + ingested tables + dossiers -> state/process/behavior tables and API."""

import json
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from engine.db import models as M
from engine.db.session import get_session
from engine.dossiers import load_dossiers
from engine.ingestion.sync import sync_source
from engine.ontology.load import ONTOLOGY_FILE, OntologyError, load_ontology, read_ontology
from engine.registry import bootstrap
from tests.conftest import TEST_DB, make_client, official_sources

SOURCE_TABLES = (M.Person, M.Mandate, M.PartyMembership, M.Committee, M.CommitteeMembership, M.DossierItem,
                 M.Claim, M.NewsItem, M.NewsMention, M.RawRecord)


@pytest.fixture(scope="module")
def factory():
    engine = create_engine(TEST_DB)
    try:
        engine.connect().close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test database unavailable: {exc}")
    env = dict(os.environ, POLITEIA_DATABASE_URL=TEST_DB)
    for cmd in ("downgrade", "upgrade"):
        subprocess.run([sys.executable, "-m", "alembic", cmd, "base" if cmd == "downgrade" else "head"],
                       check=True, env=env, capture_output=True)
    f = sessionmaker(engine, expire_on_commit=False)
    with f() as s:
        bootstrap(s)
        s.commit()
    handler, _ = official_sources()
    sync_source(f, "src_br_senado_dadosabertos", ["members"], client=make_client(handler))
    with f() as s:
        load_dossiers(s)
        s.add(M.NewsItem(id="nws_pgr", source_system_id="src_noticias_rss", feed="g1_politica", outlet="g1",
                         url="https://g1.globo.com/politica/pgr-relatorios", title="PGR analisa relatórios da PF",
                         topics=["pgr", "caso_master"]))
        s.commit()
        s.info["stats"] = load_ontology(s)
        s.commit()
    yield f
    engine.dispose()


def count(f, model, **where):
    with f() as s:
        return s.scalar(select(func.count()).select_from(model).filter_by(**where))


@pytest.fixture(scope="module")
def api(factory):
    from engine.api.app import app

    def session():
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = session
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_rebuild_is_idempotent_and_leaves_source_tables_alone(factory):
    with factory() as s:
        first = load_ontology(s)
        s.commit()
    before = {m: count(factory, m) for m in SOURCE_TABLES}
    with factory() as s:
        second = load_ontology(s)
        s.commit()
    assert first == second
    assert {m: count(factory, m) for m in SOURCE_TABLES} == before


def test_every_competence_office_and_holding_has_a_source(factory):
    with factory() as s:
        for model, table in ((M.Competence, "state.competences"), (M.Office, "state.offices"),
                             (M.Body, "state.bodies"), (M.OfficeHolding, "core.office_holdings"),
                             (M.Proceeding, "process.proceedings")):
            ids = set(s.scalars(select(model.id)))
            cited = set(s.scalars(select(M.FactSource.row_id).where(M.FactSource.table_name == table)))
            assert ids and ids <= cited, table
        assert all(c.legal_basis_id for c in s.scalars(select(M.Competence)))


def test_current_holders_come_from_mandates_and_dossiers(factory):
    with factory() as s:
        senators = s.scalar(select(func.count()).select_from(M.Mandate).where(
            M.Mandate.institution_id == "ins_br_senado", M.Mandate.status == "in_exercise"))
        held = dict(s.execute(select(M.OfficeHolding.office_id, func.count())
                               .group_by(M.OfficeHolding.office_id)).all())
        stf = s.scalars(select(M.OfficeHolding).where(M.OfficeHolding.office_id == "off_ministro_stf")).all()
        office = s.get(M.Office, "off_ministro_stf")
    assert held["off_senador"] == senators
    assert len(stf) == 10 and office.seats == 11
    assert all(h.nominated_by for h in stf)
    assert held["off_pres_republica"] == held["off_pres_stf"] == held["off_pgr"] == 1


def test_master_and_2027_are_proceedings_on_the_map(factory):
    with factory() as s:
        pgr = s.get(M.Proceeding, "prc_master_relatorios_pf")
        deadline = s.get(M.Deadline, "ddl_prc_master_relatorios_pf")
        cited = s.scalars(select(M.Participant).where(M.Participant.proceeding_id == pgr.id,
                                                      M.Participant.role.like("citado_%"))).all()
        race = s.get(M.Proceeding, "prc_presidencia_senado_2027")
        estimates = s.scalars(select(M.Estimate)).all()
        links = s.scalars(select(M.NewsLink).where(M.NewsLink.news_item_id == "nws_pgr")).all()
    assert pgr.competence_id == "cmp_pgr_denuncia_ministro_stf" and deadline is None
    assert cited and all(p.epistemic_status == "press_report" for p in cited)
    assert race.competence_id == "cmp_senadores_elegem_presidente"
    assert estimates and {e.label for e in estimates} == {"inferência"}
    with factory() as s:
        month_only = s.scalars(select(M.Step).where(M.Step.date_label == "2026-01")).all()
        actors = s.scalars(select(M.Participant).where(M.Participant.role == "ator_processual")).all()
    assert month_only and all(st.happened_on is None for st in month_only)
    assert next(a for a in actors if a.label == "Presidente do STF").epistemic_status == "press_report"
    assert {(n.target_kind, n.target_id) for n in links} == {("analysis", "ana_caso_master"),
                                                             ("proceeding", "prc_master_relatorios_pf")}


def test_api_exposes_the_map(api):
    d = api.get("/v1/ontologia").json()
    assert {p["id"] for p in d["powers"] if p["constitutional"]} == {
        "pow_legislativo", "pow_executivo", "pow_judiciario",
    }
    assert next(p for p in d["powers"] if p["id"] == "grp_funcoes_justica")["constitutional"] is False
    assert not any(p["id"] == "pow_controle" for p in d["powers"])
    by_id = {b["id"]: b for b in d["bodies"]}
    assert by_id["bod_tcu"]["power_id"] == "pow_legislativo"
    assert by_id["bod_tcu"]["parent_id"] is None
    assert all(by_id[b]["power_id"] == "pow_executivo" for b in ("bod_pf", "bod_cgu", "bod_agu"))
    assert all(by_id[b]["power_id"] == "grp_funcoes_justica" for b in ("bod_pgr", "bod_dpu"))
    judiciary = {b["id"] for b in d["bodies"] if b["power_id"] == "pow_judiciario"}
    assert {"bod_stf", "bod_stj", "bod_tse", "bod_tst", "bod_stm", "bod_cnj"} <= judiciary
    assert all(b["legal_basis_id"] for b in d["bodies"] if b["id"] in judiciary)
    # No invented holders or administrative subordination of other courts to the STF.
    assert all(b["parent_id"] is None for b in d["bodies"] if b["id"] in judiciary)
    assert next(b for b in d["bodies"] if b["id"] == "bod_stj")["holders"] == 0
    stf = next(o for o in d["offices"] if o["id"] == "off_ministro_stf")
    assert stf["holders"] == 10 and stf["vacancies"] == 1
    assert next(b for b in d["bodies"] if b["id"] == "bod_stf")["holders"] == 10
    flow = sorted((c["flow_order"], c["verb"]) for c in d["competences"] if c["flow"] == "nomeacao_ministro_stf")
    assert [verb for _, verb in flow][-1] == "Nomear"
    assert all(h["office_id"] != "off_membro_comissao" for h in d["holdings"])
    assert all(h["sources"] for h in d["holdings"] if h["origin"] == "mandate")
    master = next(p for p in d["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    assert master["deadlines"] == [] and master["news"][0]["url"].endswith("pgr-relatorios")
    assert all(st["sources"] for st in master["steps"] if st["status"] == "done")
    assert any(s["outlet"] == "CBN" and s["kind"] == "analysis" for s in master["sources"])
    assert not any(s["outlet"] == "CBN" and s["kind"] == "analysis"
                   for st in master["steps"] if st["status"] == "done" for s in st["sources"])
    race = next(a for a in d["analyses"] if a["id"] == "ana_presidencia_2027")
    assert all(e["sources"] for e in race["estimates"])
    links = api.get("/v1/ontologia/ligacoes/ins_br_senado").json()
    assert links["kind"] == "vote_agreement" and isinstance(links["links"], list)
    assert api.get("/v1/ontologia/ligacoes/ins_nao_existe").status_code == 404


def test_master_editorial_stays_in_dossier_without_becoming_a_proceeding_step(api):
    dossier = api.get("/v1/dossies/stf-caso-master").json()
    editorial = next(item for item in dossier["items"]["timeline_event"] if item["id"] == "tl_master_56")
    assert editorial["status"] == "analysis" and editorial["sources"]

    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    steps = {step["id"]: step for step in proceeding["steps"]}
    assert "stp_tl_master_56" not in steps
    assert steps["stp_tl_master_49"]["status"] == "done"


def test_december_8_dossier_updates_keep_source_attribution(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-08"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_58": ("2026-12-07", "C-Level Folha", "press_report"),
        "tl_master_59": ("2026-12-07", "Agência Câmara de Notícias", "official"),
        "tl_master_60": ("2026-12-08", "UOL (Daniela Lima)", "press_report"),
        "tl_master_61": ("2026-12-08", "Folha de S.Paulo (Painel)", "press_report"),
    }
    for item_id, (date, outlet, kind) in expected.items():
        assert any(source["url"].startswith("https://") and
                   (source["date"], source["outlet"], source["kind"]) == (date, outlet, kind)
                   for source in timeline[item_id]["sources"])
    assert timeline["tl_master_60"]["status"] == "press_report"
    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    assert not any(step["id"] == "stp_tl_master_60" for step in proceeding["steps"])

    senate = api.get("/v1/dossies/presidencia-2027").json()
    assert senate["as_of"] >= "2026-12-08"
    sources = senate["items"]["contest"][0]["sources"]
    dated = {(source["outlet"], source["kind"]) for source in sources
             if source["date"] == "2026-12-07" and source["url"].startswith("https://")}
    assert {("Metrópoles (Gustavo Zucchi)", "press_report"), ("Estadão (Eliane Cantanhêde)", "analysis")} <= dated


def test_december_9_master_dossier_updates_and_fine_correction(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-09"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    fine = timeline["tl_master_61"]
    assert "R$ 2 mil por dia, limitada a R$ 30 mil no total" in fine["text"]
    expected = {
        "tl_master_61": ("2026-12-08", "G1", "press_report"),
        "tl_master_62": ("2026-12-08", "O Bastidor", "press_report"),
        "tl_master_63": ("2026-12-08", "C-Level Folha", "press_report"),
        "tl_master_64": ("2026-12-08", "Agência Brasília", "official"),
        "tl_master_65": ("2026-12-08", "Poder360", "press_report"),
        "tl_master_66": ("2026-12-09", "O Globo", "press_report"),
    }
    for item_id, (date, outlet, kind) in expected.items():
        assert any(source["url"].startswith("https://") and
                   (source["date"], source["outlet"], source["kind"]) == (date, outlet, kind)
                   for source in timeline[item_id]["sources"])
    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    steps = {step["id"] for step in proceeding["steps"]}
    assert "stp_tl_master_65" in steps
    assert {"stp_tl_master_62", "stp_tl_master_63", "stp_tl_master_64", "stp_tl_master_66"}.isdisjoint(steps)


def test_december_10_dossiers_distinguish_reported_events_from_projections(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-10"
    status = master["items"]["current_status"][0]
    assert status["received_on"] >= "2026-12-10"
    assert "deadline_estimate" not in status
    assert "CBN projeta para 2027" in status["deadline_note"]
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_67": {("2026-12-09", "O Globo", "press_report"),
                         ("2026-12-09", "Folha de S.Paulo", "press_report")},
        "tl_master_68": {("2026-12-09", "Portal de Notícias do STF", "official")},
        "tl_master_69": {("2026-12-09", "Agência Senado", "official")},
        "tl_master_70": {("2026-12-09", "Correio Braziliense", "press_report")},
        "tl_master_71": {("2026-12-10", "CNN Brasil", "press_report")},
    }
    for item_id, sources in expected.items():
        assert sources <= {(s["date"], s["outlet"], s["kind"]) for s in timeline[item_id]["sources"]
                           if s["url"].startswith("https://")}
    assert "não é prova de ilícito" in timeline["tl_master_67"]["text"]
    assert timeline["tl_master_71"]["status"] == "press_report"
    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    steps = {step["id"] for step in proceeding["steps"]}
    assert "stp_tl_master_67" in steps
    assert {"stp_tl_master_68", "stp_tl_master_69", "stp_tl_master_70", "stp_tl_master_71"}.isdisjoint(steps)

    senate = api.get("/v1/dossies/presidencia-2027").json()
    assert senate["as_of"] >= "2026-12-09"
    contest = senate["items"]["contest"][0]
    assert "aliados de Marinho dizem ter 38 apoios declarados e projetam chegar a 44" in contest["note"]
    assert "Alcolumbre buscava uma reunião reservada com Valdemar Costa Neto" in contest["note"]
    sources = {(s["outlet"], s["kind"]) for s in contest["sources"]
               if s["date"] == "2026-12-09" and s["url"].startswith("https://")}
    assert {("Revista Oeste", "press_report"), ("Poder360", "press_report")} <= sources


def test_december_11_dossier_updates_keep_procedural_facts_and_campaign_claims_separate(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_78": ("official_reported", "Segunda Turma, ainda sem data marcada",
                         {("CNN Brasil", "press_report"), ("Folha de S.Paulo", "press_report")}),
        "tl_master_79": ("fact_reported", "boletim médico",
                         {("g1", "press_report")}),
        "tl_master_80": ("official_reported", "PETs 16.662 e 16.704",
                         {("Portal de Notícias do STF", "official")}),
        "tl_master_81": ("official_reported", "maioria absoluta (seis votos)",
                         {("Valor Econômico", "press_report")}),
    }
    for item_id, (status, excerpt, sources) in expected.items():
        item = timeline[item_id]
        assert item["status"] == status
        assert excerpt in item["text"]
        assert item["date"] == "2026-12-11"
        assert sources == {(s["outlet"], s["kind"]) for s in item["sources"]
                           if s["date"] == item["date"] and s["url"].startswith("https://")}
    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    steps = {step["id"] for step in proceeding["steps"]}
    assert "tl_master_44" in timeline
    assert {f"stp_tl_master_{number}" for number in (44, 78, 79, 80, 81)}.isdisjoint(steps)

    senate = api.get("/v1/presidencia/2027").json()
    claim = next(c for c in senate["claims"] if c["id"] == "cl2027_efraim_41")
    assert claim["subject_label"] == "Efraim Filho"
    assert claim["claim_type"] == "declaration"
    assert claim["stated_on"] == "2026-12-11"
    assert "41 votos" in claim["statement"]
    assert "não confirma votos no escrutínio secreto" in claim["statement"]
    assert {s["outlet"] for s in claim["sources"] if s["url"].startswith("https://")} == {"SBT News"}


def test_curated_file_rejects_competence_without_legal_basis(tmp_path):
    doc = json.loads(ONTOLOGY_FILE.read_text(encoding="utf-8"))
    doc["competences"][0]["legal_basis"] = "lei_inexistente"
    bad = tmp_path / "uniao.json"
    bad.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(OntologyError, match="legal_basis"):
        read_ontology(bad)
    assert read_ontology()["competences"]


def test_december_12_dossier_updates_keep_reports_and_archiving_in_context(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-12"
    status = master["items"]["current_status"][0]
    assert status["received_on"] == "2026-12-11"
    assert "remeteu os relatórios em 10 de dezembro" in status["deadline_note"]
    assert "cerca de 220 páginas" in status["deadline_note"]
    assert "CBN projeta para 2027" in status["deadline_note"]
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_82": ("2026-12-11", "official_reported", "23h59 de 16 de dezembro",
                         {("Folha de S.Paulo", "press_report")}),
        "tl_master_83": ("2026-12-12", "fact_reported", "não é prova de ilícito",
                         {("Folha de S.Paulo", "press_report")}),
        "tl_master_84": ("2026-12-12", "official_reported", "não é juízo sobre as suspeitas",
                         {("g1", "press_report")}),
    }
    for item_id, (date, status_value, excerpt, sources) in expected.items():
        item = timeline[item_id]
        assert item["date"] == date
        assert item["status"] == status_value
        assert excerpt in item["text"]
        assert sources == {(s["outlet"], s["kind"]) for s in item["sources"]
                           if s["date"] == date and s["url"].startswith("https://")}
    assert any(s["outlet"] == "CNN Brasil" and s["date"] == "2026-12-13"
               for s in timeline["tl_master_82"]["sources"])
    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    steps = {step["id"] for step in proceeding["steps"]}
    assert {f"stp_tl_master_{number}" for number in (82, 83, 84)}.isdisjoint(steps)


def test_december_14_dossier_distinguishes_vista_reports_from_proceeding_steps(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-14"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_85": ("2026-12-13", "official_reported", "processo cível distinto", "VEJA"),
        "tl_master_86": ("2026-12-14", "press_report", "terça-feira, 15 de dezembro", "PlatôBR"),
        "tl_master_87": ("2026-12-14", "press_report", "quarta-feira, 16 de dezembro", "UOL"),
        "tl_master_88": ("2026-12-14", "official_reported", "sessão administrativa virtual", "CNN Brasil"),
    }
    for item_id, (date, status, excerpt, outlet) in expected.items():
        item = timeline[item_id]
        assert (item["date"], item["status"], item["project_as_step"]) == (date, status, False)
        assert excerpt in item["text"]
        assert any(source["url"].startswith("https://") and
                   (source["outlet"], source["date"], source["kind"]) == (outlet, date, "press_report")
                   for source in item["sources"])
    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    assert {f"stp_{item_id}" for item_id in expected}.isdisjoint(step["id"] for step in proceeding["steps"])


def test_december_17_dossiers_distinguish_returned_vista_from_reporting(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-17"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_99": ("2026-12-16", "CNN Brasil", "press_report", "devolveu a vista na PET 16.662"),
        "tl_master_100": ("2026-12-16", "Portal de Notícias do STF", "official", "98,63%"),
        "tl_master_101": ("2026-12-16", "Valor Econômico", "press_report", "não comprovam ilícito"),
        "tl_master_102": ("2026-12-16", "Central Piauí", "press_report", "entregou o passaporte"),
        "tl_master_103": ("2026-12-16", "Valor Econômico", "press_report", "não indica prazo oficial"),
        "tl_master_104": ("2026-12-17", "SBT News", "press_report", "não entrou na pauta"),
    }
    for item_id, (date, outlet, kind, excerpt) in expected.items():
        item = timeline[item_id]
        assert item["date"] == date
        assert excerpt in item["text"]
        assert any(source["url"].startswith("https://") and
                   (source["outlet"], source["date"], source["kind"]) == (outlet, date, kind)
                   for source in item["sources"])

    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    steps = {step["id"] for step in proceeding["steps"]}
    assert steps & {f"stp_{item_id}" for item_id in expected} == {"stp_tl_master_99"}

    senate = api.get("/v1/dossies/presidencia-2027").json()
    assert senate["as_of"] >= "2026-12-16"
    contest = senate["items"]["contest"][0]
    assert "conta 48 votos para Alcolumbre" in contest["note"]
    assert "não votos confirmados" in contest["note"]
    assert "55 pedidos de impeachment" in contest["note"]
    assert any(source["url"].startswith("https://apublica.org/") and
               (source["outlet"], source["date"], source["kind"]) == ("Agência Pública", "2026-12-16", "press_report")
               for source in contest["sources"])


def test_december_19_dossiers_distinguish_reports_and_plans_from_proceeding_steps(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-19"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_112": ("2026-12-15", "official_reported", "R$ 995 milhões", {"Agência Brasil", "g1"}),
        "tl_master_113": ("2026-12-18", "press_report", "21/10/2024", {"g1"}),
        "tl_master_114": ("2026-12-18", "planned", "fevereiro de 2027", {"VEJA"}),
        "tl_master_115": ("2026-12-18", "official_reported", "processo cível distinto", {"O Globo"}),
    }
    for item_id, (date, status, excerpt, outlets) in expected.items():
        item = timeline[item_id]
        assert (item["date"], item["status"], item["project_as_step"]) == (date, status, False)
        assert excerpt in item["text"]
        assert outlets == {s["outlet"] for s in item["sources"] if s["url"].startswith("https://") and
                           (s["date"], s["kind"]) == ("2026-12-18", "press_report")}

    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    assert {f"stp_{item_id}" for item_id in expected}.isdisjoint(step["id"] for step in proceeding["steps"])

    senate = api.get("/v1/dossies/presidencia-2027").json()
    assert senate["as_of"] >= "2026-12-19"
    contest = senate["items"]["contest"][0]
    assert "busca 15 apoios entre PP, Republicanos e PSD" in contest["note"]
    assert "meta de campanha, não de votos confirmados" in contest["note"]
    claim = next(c for c in senate["claims"] if c["id"] == "cl2027_michelle_apoio_marinho")
    assert (claim["claim_type"], claim["stated_on"], claim["position"]) == (
        "declaration", "2026-12-17", "Rogério Marinho")
    for entry in (contest, claim):
        assert any(s["url"].startswith("https://noticias.r7.com/") and
                   (s["outlet"], s["date"], s["kind"]) == ("R7", "2026-12-19", "analysis") for s in entry["sources"])


def test_december_21_master_dossier_keeps_press_reports_out_of_proceeding_steps(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-21"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_118": ("Consultor Jurídico", "press_report", "pediu acesso ao relatório final"),
        "tl_master_119": ("VEJA (Robson Bonin)", "press_report", "não identifica os supostos destinatários"),
        "tl_master_120": ("Agência Brasil", "official_reported", "adesão integral"),
    }
    for item_id, (outlet, status, excerpt) in expected.items():
        item = timeline[item_id]
        assert (item["date"], item["status"], item["project_as_step"]) == ("2026-12-20", status, False)
        assert excerpt in item["text"]
        assert any(s["url"].startswith("https://") and
                   (s["outlet"], s["date"], s["kind"]) == (outlet, "2026-12-20", "press_report")
                   for s in item["sources"])

    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    assert {f"stp_{item_id}" for item_id in expected}.isdisjoint(step["id"] for step in proceeding["steps"])


def test_december_22_master_dossier_keeps_separate_proceedings_and_reports_out_of_steps(api):
    master = api.get("/v1/dossies/stf-caso-master").json()
    assert master["as_of"] >= "2026-12-22"
    timeline = {item["id"]: item for item in master["items"]["timeline_event"]}
    expected = {
        "tl_master_121": ("2026-12-21", "official_reported", "Hugo Motta", "G1", "press_report"),
        "tl_master_122": ("2026-12-22", "press_report", "R$ 43,7 milhões", "O Globo (Malu Gaspar)", "press_report"),
        "tl_master_123": (
            "2026-12-21", "press_report", "Renato Dias de Brito Gomes", "Folha de S.Paulo", "press_report",
        ),
        "tl_master_124": ("2026-12-21", "official", "ACO 3755", "STF", "official"),
        "tl_master_125": ("2026-12-21", "official_reported", "2.567/2026", "Correio Braziliense", "press_report"),
    }
    for item_id, (date, status, excerpt, outlet, kind) in expected.items():
        item = timeline[item_id]
        assert (item["date"], item["status"], item["project_as_step"]) == (date, status, False)
        assert excerpt in item["text"]
        assert any(s["url"].startswith("https://") and
                   (s["outlet"], s["date"], s["kind"]) == (outlet, date, kind)
                   for s in item["sources"])

    ontology = api.get("/v1/ontologia").json()
    proceeding = next(p for p in ontology["proceedings"] if p["id"] == "prc_master_relatorios_pf")
    assert {f"stp_{item_id}" for item_id in expected}.isdisjoint(step["id"] for step in proceeding["steps"])
