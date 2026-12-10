"""Inteligencia Fitossanitaria, etapas E1 a E4 (aprovadas pelo Alan em 09/12/2026): modelo da mancha-alvo em modo sombra,
clima diario consolidado por ponto de clima, processamento diario (busca BioScout + clima) e a tela do Master.

Rodar a partir de webapp/:  python -m unittest tests.test_inteligencia
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

os.environ.setdefault("BIOSCOUT_DB_PATH", os.path.join(tempfile.mkdtemp(), "teste.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as webapp  # noqa: E402
import models  # noqa: E402
import weather_forecast  # noqa: E402
import data_reader  # noqa: E402
import virtual_farms  # noqa: E402
from inteligencia import clima_diario, eventos, indices, inoculo, irf  # noqa: E402

LAT, LON = -13.1111, -55.2222


def _horas(dias, base=20.0):
    """24 horas por dia: temp = base + hora/2, UR = 70 + hora (>= 90 a partir das 20h), 0,5 mm nas horas pares."""
    horas = {}
    for i, dia in enumerate(dias):
        for h in range(24):
            horas[f"{dia}T{h:02d}:00"] = [base + i + h / 2, 70 + h, 0.5 if h % 2 == 0 else 0.0, 180]
    return horas


class InteligenciaE1Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        models.init_db()
        # A rodada automatica do agendador (thread do site) nao pode pegar a trava no meio dos testes.
        models.set_setting("fito_ultimo_dia", webapp._agora_cuiaba_dt().strftime("%Y-%m-%d"))
        if not models.get_user_by_username(models.MASTER_PRINCIPAL):
            models.create_user(models.MASTER_PRINCIPAL, "x", is_master=True)
        if not models.get_user_by_username("Zzz Admin Fito"):
            models.create_user("Zzz Admin Fito", "x", is_admin=True)

    def setUp(self):
        self.site = models.create_virtual_farm("Zzz Teste Fito", LAT, LON, 30)
        self.chave_om = weather_forecast.chave_ponto(LAT, LON)
        self.hoje = date.fromisoformat(weather_forecast.horas_guardadas("pontos", "x")[1])
        self.dias = [(self.hoje + timedelta(days=d)).isoformat() for d in range(-3, 3)]
        store = weather_forecast._carregar()
        store["pontos"][self.chave_om] = {"horas": _horas(self.dias), "utc_offset": -4 * 3600, "fonte": "Open-Meteo"}
        self.patches = [
            mock.patch.object(webapp, "_weather_coords_all", return_value={self.site: (LAT, LON)}),
            mock.patch.object(webapp, "_estacao_oficial_do_site", return_value=None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        store = weather_forecast._carregar()
        store["pontos"].pop(self.chave_om, None)
        store["estacoes"].pop("BR:Z999", None)
        site = models.fito_site_clima()
        for s in list(site):
            if "Zzz" in s:
                models.delete_virtual_farm(s)
        conn = models.get_db()
        conn.execute("DELETE FROM fito_clima_diario WHERE ponto_chave LIKE ? OR ponto_chave = 'estacao:BR:Z999'",
                     (f"om:{self.chave_om}",))
        conn.commit()
        conn.close()
        for s in [v["site_name"] for v in models.get_all_virtual_farms() if "Zzz" in v["nome"]]:
            models.delete_virtual_farm(s)

    def _logado(self, nome):
        c = webapp.app.test_client()
        with c.session_transaction() as s:
            s["_user_id"] = str(models.get_user_by_username(nome)["id"])
            s["_fresh"] = True
        return c

    def test_modelo_mancha_alvo_em_sombra(self):
        ativos = models.fito_modelos(models.FITO_DOENCA_INICIAL, so_ativos=True)
        self.assertEqual(len(ativos), 1)
        m = ativos[0]
        self.assertEqual((m["versao"], m["modo"], m["culturas"]), (1, "sombra", ["Soja"]))
        self.assertEqual((m["temp_min"], m["temp_max"], m["ur_min"], m["molhamento_min_h"]), (25, 30, 90, 12))
        conn = models.get_db()
        models._semear_modelos_fito(conn)  # semeia uma vez so'
        conn.commit()
        conn.close()
        self.assertEqual(len(models.fito_modelos(models.FITO_DOENCA_INICIAL)), 1)

    def test_agregar_dia(self):
        valores = [[20, 95, 1.0, 0], [30, 85, None, 0], [None, 99, 5, 0], [25, None, 0.5, 0]]
        self.assertEqual(clima_diario.agregar_dia(valores), {
            "temp_media": 25.0, "temp_min": 20, "temp_max": 30, "ur_media": 90.0, "horas_ur90": 1,
            "chuva_mm": 1.5, "horas_validas": 3})
        self.assertIsNone(clima_diario.agregar_dia([[None, 90, 1, 0]]))

    def test_processamento_bate_com_as_horas_guardadas(self):
        proc = webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        self.assertTrue(proc)
        ligacao = models.fito_site_clima()[self.site]
        self.assertEqual((ligacao["ponto_principal"], ligacao["ponto_reserva"]), (f"om:{self.chave_om}", None))
        linhas = models.fito_clima_diario(f"om:{self.chave_om}")
        self.assertEqual([l["data"] for l in linhas], self.dias)
        horas = _horas(self.dias)
        for l in linhas:
            do_dia = [v for t, v in horas.items() if t.startswith(l["data"])]
            temps = [v[0] for v in do_dia]
            self.assertAlmostEqual(l["temp_media"], sum(temps) / 24, places=2)
            self.assertEqual((l["temp_min"], l["temp_max"]), (min(temps), max(temps)))
            self.assertEqual(l["horas_ur90"], 4)  # 20h-23h
            self.assertEqual(l["chuva_mm"], 6.0)
            self.assertEqual(l["horas_validas"], 24)
            self.assertEqual(l["origem"], "modelo" if l["data"] < self.hoje.isoformat() else "previsto")
        # Idempotente: rodar de novo nao duplica nem muda
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        sem_hora = lambda ls: [{k: v for k, v in l.items() if k != "atualizado_em"} for l in ls]  # noqa: E731
        self.assertEqual(sem_hora(models.fito_clima_diario(f"om:{self.chave_om}")), sem_hora(linhas))
        ultimo = models.fito_processamentos(1)[0]
        self.assertEqual(ultimo["situacao"], "ok")
        self.assertGreaterEqual(ultimo["resumo"]["dias_gravados"], len(self.dias))

    def test_estacao_oficial_e_principal(self):
        store = weather_forecast._carregar()
        store["estacoes"]["BR:Z999"] = {"horas": _horas(self.dias, base=10.0), "fonte": "INMET"}
        with mock.patch.object(webapp, "_estacao_oficial_do_site", return_value=("BR", "Z999", "MT")):
            webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        ligacao = models.fito_site_clima()[self.site]
        self.assertEqual((ligacao["ponto_principal"], ligacao["ponto_reserva"]), ("estacao:BR:Z999", f"om:{self.chave_om}"))
        linhas = models.fito_clima_diario("estacao:BR:Z999")
        # estacao: so' o que ja' foi medido (ate' hoje), tudo "medido"
        self.assertEqual([l["data"] for l in linhas], [d for d in self.dias if d <= self.hoje.isoformat()])
        self.assertEqual({l["origem"] for l in linhas}, {"medido"})
        self.assertEqual(linhas[0]["fonte"], "INMET")

    def test_tela_so_master_e_conferencia(self):
        self.assertEqual(self._logado("Zzz Admin Fito").get("/inteligencia").status_code, 403)
        master = self._logado(models.MASTER_PRINCIPAL)
        self.assertIn('href="/inteligencia"', master.get("/mapa").get_data(as_text=True))
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        html = master.get("/inteligencia", query_string={"fazenda": self.site}).get_data(as_text=True)
        self.assertIn("Inteligência Fitossanitária", html)
        self.assertIn("modo sombra", html)
        self.assertEqual(html.count('<span class="text-success">✔</span>'), len(self.dias))

    def test_salvar_modelo(self):
        m = models.fito_modelos(models.FITO_DOENCA_INICIAL, so_ativos=True)[0]
        master = self._logado(models.MASTER_PRINCIPAL)
        url = f"/inteligencia/modelo/{m['id']}"
        resp = master.post(url, data={"temp_otima_min": "26,5", "temp_otima_max": "28", "culturas_enviado": "1",
                                      "culturas": ["Nao existe"]}, headers={"X-Autosave": "1"})
        self.assertTrue(resp.get_json()["ok"])
        salvo = models.fito_modelo(m["id"])
        self.assertEqual((salvo["temp_otima_min"], salvo["temp_otima_max"], salvo["culturas"]), (26.5, 28, []))
        resp = master.post(url, data={"temp_otima_min": "35"}, headers={"X-Autosave": "1"})  # fora de ordem
        self.assertFalse(resp.get_json()["ok"])
        resp = master.post(url, data={"ur_min": "120"}, headers={"X-Autosave": "1"})
        self.assertFalse(resp.get_json()["ok"])
        self.assertEqual(models.fito_modelo(m["id"])["ur_min"], m["ur_min"])
        self.assertEqual(self._logado("Zzz Admin Fito").post(url, data={"ur_min": "80"}).status_code, 403)
        models.fito_atualizar_modelo(m["id"], {"temp_otima_min": None, "temp_otima_max": None, "culturas": m["culturas"]})

    def test_nova_versao(self):
        m = models.fito_modelos(models.FITO_DOENCA_INICIAL, so_ativos=True)[0]
        master = self._logado(models.MASTER_PRINCIPAL)
        self.assertEqual(master.post(f"/inteligencia/modelo/{m['id']}/nova-versao").status_code, 302)
        ativos = models.fito_modelos(models.FITO_DOENCA_INICIAL, so_ativos=True)
        self.assertEqual(len(ativos), 1)
        self.assertEqual(ativos[0]["versao"], m["versao"] + 1)
        self.assertEqual(ativos[0]["molhamento_min_h"], m["molhamento_min_h"])
        self.assertFalse(models.fito_modelo(m["id"])["ativo"])
        # volta como estava
        conn = models.get_db()
        conn.execute("DELETE FROM fito_modelo_doenca WHERE id = ?", (ativos[0]["id"],))
        conn.execute("UPDATE fito_modelo_doenca SET ativo = 1 WHERE id = ?", (m["id"],))
        conn.commit()
        conn.close()

    def test_renomear_fazenda_leva_a_ligacao(self):
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        novo = models.update_virtual_farm(self.site, "Zzz Teste Fito 2", LAT, LON, 30)
        ligacoes = models.fito_site_clima()
        self.assertNotIn(self.site, ligacoes)
        self.assertIn(novo or '"Zzz Teste Fito 2" - OneAgro', ligacoes)

    def test_agendado_uma_vez_por_dia(self):
        chamadas = []
        agora = webapp._agora_cuiaba_dt().replace(hour=6, minute=0)
        for k in ("fito_ultimo_dia", "fito_tentativa"):
            models.set_setting(k, "")

        class _Thread:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                self.target()

        with mock.patch.object(webapp, "_agora_cuiaba_dt", return_value=agora), \
                mock.patch.object(webapp.threading, "Thread", _Thread), \
                mock.patch.object(webapp, "_fito_rodada", side_effect=lambda **kw: chamadas.append(kw)):
            webapp._fito_agendado()
            webapp._fito_agendado()  # tentativa ha menos de 30 min
        self.assertEqual(len(chamadas), 1)
        self.assertTrue(chamadas[0]["buscar_bioscout"])
        with mock.patch.object(webapp, "_agora_cuiaba_dt", return_value=agora.replace(hour=4)), \
                mock.patch.object(webapp, "_fito_rodada", side_effect=lambda **kw: chamadas.append(kw)):
            models.set_setting("fito_tentativa", "")
            webapp._fito_agendado()  # antes das 5h
        self.assertEqual(len(chamadas), 1)
        for k in ("fito_ultimo_dia", "fito_tentativa"):
            models.set_setting(k, "")

    def test_rodada_busca_bioscout_e_marca_o_dia(self):
        with mock.patch.object(webapp, "_fito_buscar_bioscout", return_value=None) as busca:
            webapp._fito_rodada(disparado_por="agendador", buscar_bioscout=True)
        busca.assert_called_once()
        self.assertEqual(models.fito_processamentos(1)[0]["resumo"]["bioscout"], "ok")
        self.assertEqual(models.get_setting("fito_ultimo_dia"), webapp._agora_cuiaba_dt().strftime("%Y-%m-%d"))
        models.set_setting("fito_ultimo_dia", "")


if __name__ == "__main__":
    unittest.main()


class InteligenciaE2Test(unittest.TestCase):
    """Pressao de inoculo: confere com o spore_counts.csv, com o compute_status e com o IDW da aba Graficos."""
    DOENCA = "Target Spot"

    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        models.init_db()
        # A rodada automatica do agendador (thread do site) nao pode pegar a trava no meio dos testes.
        models.set_setting("fito_ultimo_dia", webapp._agora_cuiaba_dt().strftime("%Y-%m-%d"))
        if not models.get_user_by_username(models.MASTER_PRINCIPAL):
            models.create_user(models.MASTER_PRINCIPAL, "x", is_master=True)
        cls.lookup = data_reader.build_disease_concentration_lookup(data_reader._todas_leituras())
        cls.coords = data_reader.read_site_coordinates()
        cls.reais = sorted({s for s, d in cls.lookup if d == cls.DOENCA and s in cls.coords})
        cls.fim = max(l["data"] for k, v in cls.lookup.items() for l in v)

    def setUp(self):
        if not self.reais:
            self.skipTest("spore_counts.csv sem mancha-alvo")

    def tearDown(self):
        for s in [v["site_name"] for v in models.get_all_virtual_farms() if "Zzz" in v["nome"]]:
            models.delete_virtual_farm(s)
        conn = models.get_db()
        conn.execute("DELETE FROM fito_inoculo_diario")
        conn.commit()
        conn.close()

    def _csv_do_dia(self):
        """Lido direto do CSV, sem o lookup: (fazenda, doenca, dia) -> linha mais recente do dia."""
        por_dia = {}
        for row in data_reader._todas_leituras():
            if row.get("displayName") != self.DOENCA or data_reader._to_float(row.get("concentration")) is None:
                continue
            chave = (row["siteName"], row["samplingStartTime"][:10])
            if chave not in por_dia or row["samplingStartTime"] > por_dia[chave]["samplingStartTime"]:
                por_dia[chave] = row
        return por_dia

    def test_fazendas_reais_conferem_com_o_csv_e_o_status(self):
        csv_dia = self._csv_do_dia()
        dias_com_leitura = 0
        for site in self.reais:
            linhas = inoculo.calcular(site, self.DOENCA, None, self.lookup, self.fim)
            self.assertTrue(linhas)
            for l in linhas:
                row = csv_dia.get((site, l["data"]))
                if l["data"] < inoculo.INICIO_HISTORICO:
                    self.fail("dia antes do inicio do historico")
                if row is None:
                    self.assertEqual(l["origem"], "sem_leitura")
                    self.assertIsNone(l["concentracao"])
                    continue
                dias_com_leitura += 1
                conc = data_reader._to_float(row["concentration"])
                self.assertEqual(l["origem"], "leitura")
                self.assertEqual(l["concentracao"], conc, (site, l["data"]))
                status = data_reader.compute_status(conc, data_reader._to_float(row["warningConcentrationThreshold"]),
                                                    data_reader._to_float(row["dangerConcentrationThreshold"]))
                self.assertEqual(l["status_bioscout"], status, (site, l["data"]))
                self.assertEqual(l["dias_sem_leitura"], 0)
        self.assertEqual(dias_com_leitura, sum(1 for (s, d) in csv_dia if s in self.reais and d >= inoculo.INICIO_HISTORICO))

    def test_fazenda_estimada_igual_ao_idw_dos_graficos(self):
        real = self.reais[0]
        lat, lon = self.coords[real]
        vizinhas = virtual_farms.estacoes_no_raio(lat + 0.05, lon + 0.05, 300, self.coords)
        linhas = inoculo.calcular("Zzz Estimada", self.DOENCA, vizinhas, self.lookup, self.fim)
        self.assertTrue(linhas)
        por_vizinha = {r: {h["data"]: h for h in self.lookup.get((r, self.DOENCA), [])} for r, _ in vizinhas}
        dias = [l["data"] for l in linhas]
        esperado = virtual_farms.interpolar_serie_diaria(
            vizinhas, dias, lambda r, d: (por_vizinha.get(r, {}).get(d) or {}).get("concentracao"))
        for l, v in zip(linhas, esperado):
            if v is None:
                self.assertEqual(l["origem"], "sem_leitura")
            else:
                self.assertEqual(l["origem"], "idw")
                self.assertEqual(l["concentracao"], round(v, 2))
                self.assertEqual(l["status_bioscout"],
                                 data_reader.compute_status(l["concentracao"], l["limiar_atencao"], l["limiar_perigo"]))

    def test_medias_pressao_tendencia_e_dias_sem_leitura(self):
        d0 = date(2026, 1, 10)
        leituras = [{"data": (d0 + timedelta(days=i)).isoformat(), "concentracao": c, "warn": 50, "danger": 200}
                    for i, c in enumerate([10, 10, 10, 10, 10, 10, 10, 80, 120, 400]) if c is not None]
        leituras.pop(2)  # 12/01 sem leitura
        fim = (d0 + timedelta(days=11)).isoformat()
        linhas = {l["data"]: l for l in inoculo.serie_real("Zzz", self.DOENCA, leituras, fim)}
        self.assertEqual(linhas["2026-01-12"]["origem"], "sem_leitura")
        self.assertEqual(linhas["2026-01-12"]["dias_sem_leitura"], 1)
        self.assertEqual(linhas["2026-01-12"]["media_3d"], 10)
        self.assertEqual(linhas["2026-01-16"]["tendencia"], "estavel")
        self.assertEqual(linhas["2026-01-18"]["pressao"], 0.6)
        self.assertEqual(linhas["2026-01-18"]["tendencia"], "subindo")
        self.assertEqual(linhas["2026-01-18"]["status_bioscout"], "Atencao")
        self.assertEqual(linhas["2026-01-19"]["pressao"], 1.0)  # 400/200 limitado a 1
        self.assertEqual(linhas["2026-01-19"]["status_bioscout"], "Perigo")
        self.assertAlmostEqual(linhas["2026-01-19"]["media_3d"], 200)
        self.assertEqual(linhas["2026-01-21"]["dias_sem_leitura"], 2)
        self.assertIsNone(linhas["2026-01-21"]["pressao"])

    def test_processamento_grava_tela_confere_e_cascatas(self):
        real = self.reais[0]
        lat, lon = self.coords[real]
        site = models.create_virtual_farm("Zzz Inoculo", lat + 0.05, lon + 0.05, 50)
        hoje = (date.fromisoformat(self.fim) + timedelta(days=2)).isoformat()
        with mock.patch.object(webapp, "_fito_fazendas", return_value=[real, site]), \
                mock.patch.object(webapp, "_weather_coords_all", return_value={}), \
                mock.patch.object(webapp, "_hoje_cuiaba", return_value=date.fromisoformat(hoje)):
            webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
            gravado = models.fito_inoculo(site, self.DOENCA)
            self.assertEqual(gravado[-1]["data"], hoje)
            self.assertEqual(gravado[-1]["dias_sem_leitura"], 2)
            self.assertTrue(any(d["origem"] == "idw" for d in gravado))
            self.assertTrue(any(d["origem"] == "leitura" for d in models.fito_inoculo(real, self.DOENCA)))
            proc = models.fito_processamentos(1)[0]
            self.assertEqual(proc["situacao"], "ok", proc)
            self.assertGreater(proc["resumo"]["inoculo_dias"], 15)
            # Rodada normal: so' os ultimos 15 dias.
            webapp._fito_rodada(tipo="manual", disparado_por="teste")
            resumo = models.fito_processamentos(1)[0]["resumo"]
            self.assertGreaterEqual(resumo["inoculo_series"], 2)  # todas as doencas do Brasil com leitura
            self.assertEqual(resumo["inoculo_dias"], 16 * resumo["inoculo_series"])
            c = InteligenciaE1Test._logado(self, models.MASTER_PRINCIPAL)
            html = c.get(f"/inteligencia?fazenda={site}&doenca={self.DOENCA}").get_data(as_text=True)
            self.assertIn("pressão de inóculo", html)
            self.assertIn('data-fito-grafico="esporos"', html)
            self.assertIn('id="dados-graficos-fito"', html)
            self.assertNotIn('title="As leituras mudaram', html)
            self.assertGreaterEqual(html.count('<span class="text-success">✔</span>'), 14)
        novo = models.update_virtual_farm(site, nome="Zzz Inoculo 2", lat=lat + 0.05, lon=lon + 0.05, raio_km=50)
        self.assertEqual(models.fito_inoculo(site, self.DOENCA), [])
        self.assertTrue(models.fito_inoculo(novo, self.DOENCA))
        models.delete_virtual_farm(novo)
        self.assertEqual(models.fito_inoculo(novo, self.DOENCA), [])


MODELO = {"id": 1, "doenca_en": "Target Spot", "temp_min": 25, "temp_max": 30, "ur_min": 90, "chuva_molha_mm": 0.2,
          "molhamento_min_h": 12, "tolerancia_interrupcao_h": 0, "agua_livre_inibe": 0, "janela_iih_dias": 14}


def _dia(dia, favoraveis):
    """24 horas: as da lista `favoraveis` com 27 C e UR 95; as outras 20 C e UR 60."""
    return {f"{dia}T{h:02d}:00": ([27.0, 95.0, 0.0, 0] if h in favoraveis else [20.0, 60.0, 0.0, 0]) for h in range(24)}


class InteligenciaE3Test(unittest.TestCase):
    """Eventos favoraveis a' infeccao (continuidade) e IIH."""

    def test_evento_precisa_de_horas_seguidas(self):
        seguidas = eventos.detectar(MODELO, _dia("2026-01-10", range(2, 14)), "2026-02-01T00:00")
        self.assertEqual(len(seguidas), 1)
        e = seguidas[0]
        self.assertEqual((e["inicio"], e["fim"], e["duracao_h"], e["origem"]), ("2026-01-10T02:00", "2026-01-10T13:00", 12, "observado"))
        self.assertEqual(e["severidade"], 1.0)
        # 12 horas soltas: a regra de risco atual da' 100%, mas nao ha' evento.
        soltas = _dia("2026-01-10", range(0, 24, 2))
        self.assertEqual(eventos.detectar(MODELO, soltas, "2026-02-01T00:00"), [])
        horas = [{"temp": v[0], "umidade": v[1], "chuva": v[2]} for v in soltas.values()]
        regra = {"germ_temp_min": 25, "germ_temp_max": 30, "germ_ur_min": 90, "germ_molhamento_horas": 12}
        self.assertEqual(webapp.calc_risco_diario_pct(regra, horas), 100)
        # Tolerancia de 1 h junta as horas soltas (12 favoraveis, a duracao nao conta as interrupcoes).
        com_tolerancia = eventos.detectar(dict(MODELO, tolerancia_interrupcao_h=1), soltas, "2026-02-01T00:00")
        self.assertEqual([(e["inicio"], e["fim"], e["duracao_h"]) for e in com_tolerancia],
                         [("2026-01-10T00:00", "2026-01-10T22:00", 12)])
        # 11 horas = curto demais; hora que falta quebra o evento.
        self.assertEqual(eventos.detectar(MODELO, _dia("2026-01-10", range(2, 13)), "2026-02-01T00:00"), [])
        faltando = _dia("2026-01-10", range(0, 22))
        del faltando["2026-01-10T08:00"]
        self.assertEqual(eventos.detectar(MODELO, faltando, "2026-02-01T00:00")[0]["inicio"], "2026-01-10T09:00")

    def test_evento_atravessa_a_noite_previsto_e_agua_livre(self):
        horas = {**_dia("2026-01-10", range(18, 24)), **_dia("2026-01-11", range(0, 8))}
        lista = eventos.detectar(MODELO, horas, "2026-01-11T05:00")
        self.assertEqual([(e["inicio"], e["fim"], e["origem"]) for e in lista],
                         [("2026-01-10T18:00", "2026-01-11T07:00", "previsto")])
        chuva = {t: [27.0, 70.0, 1.0, 0] for t in _dia("2026-01-10", [])}
        self.assertEqual(len(eventos.detectar(MODELO, chuva, "2026-02-01T00:00")), 1)
        self.assertEqual(eventos.detectar(dict(MODELO, agua_livre_inibe=1), chuva, "2026-02-01T00:00"), [])

    def test_severidade_pela_temperatura(self):
        m = dict(MODELO, temp_otima_min=26, temp_otima_max=28)
        self.assertEqual(eventos.fator_temperatura(m, 27), 1.0)
        self.assertEqual(eventos.fator_temperatura(m, 25), 0.5)
        self.assertEqual(eventos.fator_temperatura(m, 29), 0.75)
        longo = eventos.detectar(MODELO, _dia("2026-01-10", range(0, 24)), "2026-02-01T00:00")
        self.assertEqual(longo[0]["severidade"], 2.0)

    def test_iih(self):
        horas = {}
        for d in range(5):
            horas.update(_dia(f"2026-01-1{d}", range(0, 12)))
        lista = eventos.detectar(MODELO, horas, "2026-02-01T00:00")
        self.assertEqual(len(lista), 5)
        inoculo_dia = {f"2026-01-1{d}": {"pressao": 0.5, "dias_sem_leitura": 0} for d in range(3)}
        linhas = indices.calcular("Zzz", MODELO, lista, inoculo_dia, eventos.horas_favoraveis_por_dia(MODELO, horas),
                                  {}, "2026-01-10", "2026-01-25")
        por_dia = {l["data"]: l for l in linhas}
        esperado = lambda dias: round(min(100, 100 * sum(0.5 * 0.9 ** k for k in dias) / 2), 1)  # noqa: E731
        self.assertEqual(por_dia["2026-01-10"]["iih"], esperado([0]))
        self.assertEqual(por_dia["2026-01-14"]["iih"], esperado([0, 1, 2, 3, 4]))  # 13 e 14 usam a pressao do dia 12
        self.assertEqual(por_dia["2026-01-14"]["pressao_inoculo"], 0.5)
        self.assertEqual(por_dia["2026-01-20"]["iih"], esperado([6, 7, 8, 9, 10]))
        self.assertIsNone(por_dia["2026-01-20"]["pressao_inoculo"])  # mais de 7 dias sem leitura
        self.assertEqual(por_dia["2026-01-24"]["iih"], esperado([10, 11, 12, 13]))  # o dia 10 saiu da janela de 14
        self.assertEqual(por_dia["2026-01-25"]["iih"], esperado([11, 12, 13]))
        self.assertEqual(por_dia["2026-01-12"]["horas_favoraveis"], 12)
        self.assertEqual(indices.faixa(10, [25, 50, 75]), "Baixo")
        self.assertEqual(indices.faixa(80, [25, 50, 75]), "Muito alto")


class InteligenciaE3ProcessamentoTest(unittest.TestCase):
    """Rodada diaria grava eventos e IIH; tela e cascatas."""
    setUpClass = InteligenciaE1Test.setUpClass
    tearDown = InteligenciaE1Test.tearDown
    _logado = InteligenciaE1Test._logado

    def setUp(self):
        InteligenciaE1Test.setUp(self)
        horas = {}
        for dia in self.dias:
            horas.update(_dia(dia, range(0, 14)))
        weather_forecast._carregar()["pontos"][self.chave_om]["horas"] = horas
        models.fito_gravar_inoculo([{"site_name": self.site, "doenca_en": "Target Spot", "data": d, "pressao": 0.5,
                                     "origem": "leitura", "dias_sem_leitura": 0} for d in self.dias])

    def test_rodada_grava_eventos_iih_e_tela(self):
        proc = webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        self.assertEqual(models.fito_processamentos(1)[0]["situacao"], "ok", models.fito_processamentos(1)[0])
        self.assertTrue(proc)
        lista = models.fito_eventos(self.site, "Target Spot")
        self.assertEqual(len(lista), len(self.dias))
        agora = weather_forecast.hora_atual_guardada("pontos", self.chave_om)
        for e in lista:
            self.assertEqual(e["duracao_h"], 14)
            self.assertEqual(e["origem"], "previsto" if e["fim"] >= agora else "observado")
        indices_ = {d["data"]: d for d in models.fito_indices(self.site, "Target Spot")}
        hoje = self.hoje.isoformat()
        self.assertEqual(max(indices_), hoje)  # IIH so' ate' hoje
        observados = [d for d in self.dias if d < hoje] + ([hoje] if f"{hoje}T13:00" < agora else [])
        sev = round(14 / 12, 3)  # a severidade gravada no evento (3 casas) e' a que entra no IIH
        esperado = round(min(100, 100 * sum(sev * 0.5 * 0.9 ** k for k in range(len(observados))) / 2), 1)
        self.assertEqual(indices_[observados[-1]]["iih"], esperado)
        # Rodar de novo nao duplica.
        webapp._fito_rodada(tipo="manual", disparado_por="teste")
        self.assertEqual(len(models.fito_eventos(self.site, "Target Spot")), len(self.dias))
        c = self._logado(models.MASTER_PRINCIPAL)
        html = c.get(f"/inteligencia?fazenda={self.site}").get_data(as_text=True)
        self.assertIn("Eventos favoráveis e IIH dia a dia", html)
        self.assertIn('data-fito-grafico="risco"', html)
        self.assertIn("14 dias + 5 de previsão", html)
        self.assertIn(f"{len(observados)}</strong> evento(s) observado(s)", html)
        # Cascatas: renomear e apagar a fazenda.
        novo = models.update_virtual_farm(self.site, nome="Zzz Teste Fito E3", lat=LAT, lon=LON, raio_km=30)
        self.assertEqual(models.fito_eventos(self.site, "Target Spot"), [])
        self.assertTrue(models.fito_eventos(novo, "Target Spot"))
        self.assertTrue(models.fito_indices(novo, "Target Spot"))
        models.delete_virtual_farm(novo)
        self.assertEqual(models.fito_indices(novo, "Target Spot"), [])

    def test_modelo_incompleto_fica_de_fora(self):
        m = models.fito_modelos("Target Spot", so_ativos=True)[0]
        models.fito_atualizar_modelo(m["id"], {"molhamento_min_h": None, "segue_cadastro": 0}, por="teste")
        try:
            webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
            p = models.fito_processamentos(1)[0]
            self.assertIn("Target Spot", p["resumo"]["modelos_incompletos"])
            self.assertFalse([e for e in (p["erros"] or []) if "Target Spot" in e])
        finally:
            models.fito_atualizar_modelo(m["id"], {"molhamento_min_h": m["molhamento_min_h"],
                                                   "segue_cadastro": m["segue_cadastro"]}, por="teste")


class InteligenciaE4Test(unittest.TestCase):
    """IRF: risco dos proximos 5 dias e o acerto das previsoes."""

    def test_irf_formula(self):
        horas = {**_dia("2026-01-10", range(20, 24)), **_dia("2026-01-11", range(0, 10))}  # 14 h, termina no d+1
        horas.update({f"2026-01-12T{h:02d}:00": ([27.0, 70.0, 1.0, 0] if h < 12 else [20.0, 60.0, 0.0, 0])
                      for h in range(24)})  # d+2: 12 h favoraveis so' pela chuva
        horas.update(_dia("2026-01-13", range(0, 5)))  # d+3: curto demais
        lista = eventos.detectar(MODELO, horas, "2026-01-10T12:00")
        self.assertEqual([e["origem"] for e in lista], ["previsto", "previsto"])
        dias, valor, faixa = irf.prever(MODELO, horas, lista, "2026-01-10", 0.5, {"2026-01-12": 40})
        por_dia = {d["data_alvo"]: d for d in dias}
        self.assertEqual([d["dias_a_frente"] for d in dias], [1, 2, 3, 4, 5])
        self.assertEqual(por_dia["2026-01-11"]["irf"], 50.0)  # favorabilidade 1 (teto) x 0,5 x 1
        self.assertEqual(por_dia["2026-01-12"]["horas_so_chuva"], 12)
        self.assertEqual(por_dia["2026-01-12"]["confianca"], round(0.9 * 0.4, 3))
        self.assertEqual(por_dia["2026-01-12"]["irf"], round(100 * 1 * 0.5 * 0.9 * 0.4, 1))
        self.assertEqual(por_dia["2026-01-13"]["irf"], 0)
        self.assertEqual(por_dia["2026-01-15"]["horas_clima"], 0)
        self.assertEqual((valor, faixa), (50.0, "Alto"))
        self.assertEqual(irf.prever(MODELO, horas, lista, "2026-01-10", None, {})[1], 0)  # sem pressao = 0
        self.assertEqual(irf.prever(dict(MODELO, faixas_irf="[10, 60, 90]"), horas, lista, "2026-01-10", 0.5, {})[2],
                         "Médio")

    def test_acerto_por_faixa(self):
        site = "Zzz Acerto"
        try:
            models.fito_gravar_previsao([
                {"site_name": site, "doenca_en": "Target Spot", "data_rodada": "2026-01-01", "data_alvo": f"2026-01-0{d}",
                 "dias_a_frente": d - 1, "irf": irf_, "irf_faixa": indices.faixa(irf_, [25, 50, 75])}
                for d, irf_ in ((2, 80), (3, 80), (4, 10), (5, 10))])
            models.fito_gravar_indices([
                {"site_name": site, "doenca_en": "Target Spot", "data": f"2026-01-0{d}", "iih": 0, "severidade_dia": s}
                for d, s in ((2, 1.0), (3, 0), (4, 0), (5, 1.2))])
            acerto = models.fito_acerto_previsoes("2026-01-05", site, "Target Spot")
            self.assertEqual(acerto, {"Muito alto": {"previsoes": 2, "com_evento": 1},
                                      "Baixo": {"previsoes": 1, "com_evento": 0}})  # dia 5 ainda nao passou
        finally:
            conn = models.get_db()
            conn.execute("DELETE FROM fito_previsao_diaria WHERE site_name = ?", (site,))
            conn.execute("DELETE FROM fito_indice_diario WHERE site_name = ?", (site,))
            conn.commit()
            conn.close()


class InteligenciaE4ProcessamentoTest(unittest.TestCase):
    setUpClass = InteligenciaE1Test.setUpClass
    tearDown = InteligenciaE1Test.tearDown
    _logado = InteligenciaE1Test._logado
    setUp = InteligenciaE3ProcessamentoTest.setUp

    def test_rodada_grava_irf_e_previsao(self):
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        hoje = self.hoje.isoformat()
        previsao = models.fito_previsao(self.site, "Target Spot")
        self.assertEqual([p["dias_a_frente"] for p in previsao], [1, 2, 3, 4, 5])
        self.assertEqual({p["data_rodada"] for p in previsao}, {hoje})
        self.assertEqual(previsao[0]["irf"], 50.0)  # 14 h (teto 1) x pressao 0,5 x confianca 1
        self.assertEqual(previsao[1]["irf"], 45.0)
        self.assertEqual(previsao[2]["horas_clima"], 0)
        dia = models.fito_indices(self.site, "Target Spot", inicio=hoje)[0]
        self.assertEqual((dia["irf"], dia["irf_faixa"]), (50.0, "Alto"))
        c = self._logado(models.MASTER_PRINCIPAL)
        html = c.get(f"/inteligencia?fazenda={self.site}&doenca=Target Spot").get_data(as_text=True)
        self.assertIn("Risco futuro (IRF)", html)
        self.assertIn("IRF 50 · Alto", html)
        self.assertIn("Acerto das previsões", html)
        novo = models.update_virtual_farm(self.site, nome="Zzz Teste Fito E4", lat=LAT, lon=LON, raio_km=30)
        self.assertTrue(models.fito_previsao(novo, "Target Spot"))
        models.delete_virtual_farm(novo)
        self.assertEqual(models.fito_previsao(novo, "Target Spot"), [])


class InteligenciaDoencasBrasilTest(unittest.TestCase):
    """Todas as doencas do Brasil de Doenças e Culturas tem modelo e indices (pedido do Alan, 10/12/2026)."""
    setUpClass = InteligenciaE1Test.setUpClass
    tearDown = InteligenciaE1Test.tearDown
    _logado = InteligenciaE1Test._logado
    setUp = InteligenciaE3ProcessamentoTest.setUp
    NOVA = "Zzz Mancha Teste"
    CHILE = "Zzz Doenca Chile"

    def _limpar(self):
        conn = models.get_db()
        for en in (self.NOVA, self.CHILE):
            for tabela in ("disease_translations",):
                conn.execute(f"DELETE FROM {tabela} WHERE display_name_en = ?", (en,))
            for tabela in ("fito_modelo_doenca", "fito_indice_diario", "fito_evento_infeccao", "fito_previsao_diaria",
                           "doenca_cultura", "doenca_pais"):
                conn.execute(f"DELETE FROM {tabela} WHERE doenca_en = ?", (en,))
        conn.commit()
        conn.close()

    def _criar_doencas(self):
        self.addCleanup(self._limpar)
        conn = models.get_db()
        conn.execute("INSERT INTO disease_translations (display_name_en, nome_pt, nome_cientifico, germ_temp_min,"
                     " germ_temp_max, germ_ur_min, germ_molhamento_horas) VALUES (?, 'Zzz Mancha', 'Zzz sp.', 18, 28,"
                     " 85, 10)", (self.NOVA,))
        conn.execute("INSERT INTO disease_translations (display_name_en, nome_pt) VALUES (?, 'Zzz Chile')",
                     (self.CHILE,))
        conn.commit()
        conn.close()
        models.set_doenca_culturas(self.NOVA, ["Milho"])
        chile = next(p for p in models.get_paises_doenca_slots() if p and "chile" in p.lower())
        models.set_doenca_paises(self.CHILE, [chile])

    def test_toda_doenca_do_brasil_ganha_modelo_que_segue_o_cadastro(self):
        self._criar_doencas()
        brasil = webapp._fito_sincronizar_modelos()
        self.assertIn(self.NOVA, brasil)
        self.assertNotIn(self.CHILE, brasil)
        self.assertEqual(models.fito_modelos(self.CHILE), [])
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        self.assertEqual((m["versao"], m["modo"], m["segue_cadastro"], m["pressao_sem_monitoramento"]),
                         (1, "sombra", 1, 1))
        self.assertEqual((m["temp_min"], m["temp_max"], m["ur_min"], m["molhamento_min_h"], m["culturas"]),
                         (18, 28, 85, 10, ["Milho"]))
        # Mudou em Doenças e Culturas: o modelo acompanha.
        models.save_disease_germ_limits(self.NOVA, 20, 30, 90, 8, False)
        webapp._fito_sincronizar_modelos()
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        self.assertEqual((m["temp_min"], m["temp_max"], m["ur_min"], m["molhamento_min_h"]), (20, 30, 90, 8))
        # Mudou aqui: fica independente.
        c = self._logado(models.MASTER_PRINCIPAL)
        form = {"segue_cadastro_enviado": "1", "segue_cadastro": "1", "temp_min": "22", "temp_max": "30", "ur_min": "90",
                "molhamento_min_h": "8"}
        r = c.post(f"/inteligencia/modelo/{m['id']}", data=form, headers={"X-Autosave": "1"})
        self.assertTrue(r.get_json()["ok"])
        self.assertFalse(r.get_json().get("reload"))
        models.save_disease_germ_limits(self.NOVA, 15, 25, 80, 6, False)
        webapp._fito_sincronizar_modelos()
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        self.assertEqual((m["segue_cadastro"], m["temp_min"], m["molhamento_min_h"]), (0, 22, 8))
        # Marcar "Seguir" de novo: copia na hora e recarrega a tela.
        form.update(temp_min="22")
        r = c.post(f"/inteligencia/modelo/{m['id']}", data=form, headers={"X-Autosave": "1"})
        self.assertTrue(r.get_json()["reload"])
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        self.assertEqual((m["segue_cadastro"], m["temp_min"], m["temp_max"], m["molhamento_min_h"]), (1, 15, 25, 6))
        html = c.get("/inteligencia").get_data(as_text=True)
        self.assertIn("Zzz Mancha", html)
        self.assertNotIn("Zzz Chile", html)
        self.assertIn("🌱 Milho", html)
        self.assertIn("segue Doenças e Culturas", html)

    def test_doenca_sem_germinacao_aparece_com_o_que_falta_e_nao_e_calculada(self):
        self._criar_doencas()
        models.save_disease_germ_limits(self.NOVA, None, None, None, None, False)
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        self.assertIn(self.NOVA, models.fito_processamentos(1)[0]["resumo"]["modelos_incompletos"])
        self.assertEqual(models.fito_indices(self.site, self.NOVA), [])
        html = self._logado(models.MASTER_PRINCIPAL).get("/inteligencia").get_data(as_text=True)
        self.assertIn("⚠ falta: temperatura mínima, temperatura máxima, umidade mínima, horas de molhamento", html)

    def test_doenca_sem_esporos_usa_pressao_assumida_e_painel_mostra_todas(self):
        self._criar_doencas()
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        dias = models.fito_indices(self.site, self.NOVA)
        self.assertTrue(dias)
        self.assertTrue(all(d["pressao_inoculo"] == 1 and d["qualidade"]["pressao_assumida"] for d in dias))
        self.assertEqual(models.fito_inoculo(self.site, self.NOVA), [])
        c = self._logado(models.MASTER_PRINCIPAL)
        html = c.get(f"/inteligencia?fazenda={self.site}").get_data(as_text=True)
        self.assertIn("todas as doenças do Brasil", html)
        self.assertIn("Zzz Mancha", html)
        self.assertIn("assumida 1", html)
        html = c.get(f"/inteligencia?fazenda={self.site}&doenca={self.NOVA}").get_data(as_text=True)
        self.assertIn('id="detalhe-doenca"', html)
        self.assertIn("pressão assumida do modelo (1)", html)

    def test_cadastro_em_branco_usa_pesquisa_e_nunca_apaga(self):
        self._criar_doencas()
        conn = models.get_db()
        conn.execute("UPDATE disease_translations SET nome_cientifico = 'Colletotrichum truncatum', germ_temp_min = NULL,"
                     " germ_temp_max = NULL, germ_ur_min = NULL, germ_molhamento_horas = NULL WHERE display_name_en = ?",
                     (self.NOVA,))
        conn.commit()
        conn.close()
        webapp._fito_sincronizar_modelos()
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        self.assertEqual((m["temp_min"], m["temp_max"], m["ur_min"], m["molhamento_min_h"]), (20, 28, 95, 6))
        self.assertIn("pesquisa do site", m["fonte_cientifica"])
        conn = models.get_db()
        conn.execute("UPDATE disease_translations SET nome_cientifico = 'Zzz sp.' WHERE display_name_en = ?", (self.NOVA,))
        conn.commit()
        conn.close()
        webapp._fito_sincronizar_modelos()
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        # Sem copia: o modelo segue o cadastro de verdade (sem pesquisa e em branco la' = falta).
        self.assertEqual((m["temp_min"], m["molhamento_min_h"], m["segue_cadastro"]), (None, None, 1))

    def test_germinacao_sem_copia_no_modelo(self):
        self._criar_doencas()
        webapp._fito_sincronizar_modelos()
        m = models.fito_modelos(self.NOVA, so_ativos=True)[0]
        conn = models.get_db()
        linha = dict(conn.execute("SELECT temp_min, temp_max, ur_min, molhamento_min_h, culturas"
                                  " FROM fito_modelo_doenca WHERE id = ?", (m["id"],)).fetchone())
        conn.close()
        self.assertEqual(linha, {"temp_min": None, "temp_max": None, "ur_min": None, "molhamento_min_h": None,
                                 "culturas": "[]"})
        self.assertEqual(m["temp_min"], 18)
        models.save_disease_germ_limits(self.NOVA, 17, 29, 85, 9, False)
        self.assertEqual(models.fito_modelos(self.NOVA, so_ativos=True)[0]["temp_min"], 17)
        # Salvar outro campo na tela nao copia a germinacao.
        r = self._logado(models.MASTER_PRINCIPAL).post(f"/inteligencia/modelo/{m['id']}", data={
            "temp_min": "17", "temp_max": "29", "ur_min": "85", "molhamento_min_h": "9", "janela_iih_dias": "10",
            "segue_cadastro_enviado": "1", "segue_cadastro": "1"}, headers={"X-Autosave": "1"})
        self.assertEqual(r.status_code, 200)
        conn = models.get_db()
        linha = dict(conn.execute("SELECT temp_min, janela_iih_dias, segue_cadastro FROM fito_modelo_doenca"
                                  " WHERE id = ?", (m["id"],)).fetchone())
        conn.close()
        self.assertEqual(linha, {"temp_min": None, "janela_iih_dias": 10, "segue_cadastro": 1})
        # Nova versao: a anterior vai pro historico com os valores daquele momento.
        novo = models.fito_nova_versao(m["id"], por="teste")
        antiga = models.fito_modelo(m["id"])
        self.assertEqual((antiga["temp_min"], antiga["segue_cadastro"], antiga["ativo"]), (17, 0, 0))
        webapp._fito_sincronizar_modelos()
        self.assertEqual(models.fito_modelo(novo)["temp_min"], 17)

    def test_busca_por_nome_comum_e_oidio(self):
        self._criar_doencas()
        conn = models.get_db()
        conn.execute("INSERT INTO disease_translations (display_name_en, nome_pt, nome_cientifico) VALUES"
                     " ('Zzz Septoria Fito', 'Zzz Septoriose', 'Two Celled Spore'),"
                     " ('Zzz Powdery Fito', 'Zzz Oídio', 'Erysiphe spp. & Podosphaera spp.')")
        conn.commit()
        conn.close()
        try:
            cadastro = webapp._fito_doencas_brasil()
            sep, oid = cadastro["Zzz Septoria Fito"], cadastro["Zzz Powdery Fito"]
            self.assertEqual((sep["temp_min"], sep["molhamento_min_h"], sep["origem"]), (15, 6, "pesquisa"))
            self.assertIn("septoria", sep["busca"])
            self.assertEqual((oid["molhamento_min_h"], oid["agua_livre_inibe"], oid.get("horas_ur")),
                             (webapp.FITO_HORAS_UR_SEM_MOLHAMENTO, True, True))
            c = self._logado(models.MASTER_PRINCIPAL)
            r = c.post("/inteligencia/buscar-faltantes")
            self.assertEqual(r.status_code, 302)
            info = models.get_all_disease_info()
            self.assertEqual((info["Zzz Septoria Fito"]["germ_temp_min"], info["Zzz Septoria Fito"]["germ_molhamento_horas"]),
                             (15, 6))
            # Oidio: as horas de UR alta sao so' do motor; Doenças e Culturas continua sem molhamento.
            self.assertEqual((info["Zzz Powdery Fito"]["germ_temp_min"], info["Zzz Powdery Fito"]["germ_molhamento_horas"]),
                             (20, None))
            html = c.get("/inteligencia").get_data(as_text=True)
            self.assertIn("Buscar dados faltantes", html)
        finally:
            conn = models.get_db()
            conn.execute("DELETE FROM disease_translations WHERE display_name_en IN ('Zzz Septoria Fito', 'Zzz Powdery Fito')")
            conn.execute("DELETE FROM fito_modelo_doenca WHERE doenca_en IN ('Zzz Septoria Fito', 'Zzz Powdery Fito')")
            conn.commit()
            conn.close()

    def test_previsoes_antigas_viram_resumo(self):
        conn = models.get_db()
        conn.execute("DELETE FROM fito_acerto_resumo WHERE site_name = 'Zzz Resumo'")
        conn.commit()
        conn.close()
        models.fito_gravar_previsao([
            {"site_name": "Zzz Resumo", "doenca_en": "Zzz D", "data_rodada": "2026-01-01", "data_alvo": f"2026-01-0{d}",
             "irf_faixa": "Alto", "irf": 80} for d in (2, 3)])
        models.fito_gravar_indices([
            {"site_name": "Zzz Resumo", "doenca_en": "Zzz D", "data": "2026-01-02", "severidade_dia": 1},
            {"site_name": "Zzz Resumo", "doenca_en": "Zzz D", "data": "2026-01-03", "severidade_dia": 0}])
        antes = models.fito_acerto_previsoes("2026-02-01", "Zzz Resumo")
        self.assertEqual(antes, {"Alto": {"previsoes": 2, "com_evento": 1}})
        self.assertEqual(models.fito_limpar_previsoes("2026-02-01") >= 2, True)
        self.assertEqual(models.fito_previsao("Zzz Resumo", "Zzz D"), [])
        self.assertEqual(models.fito_acerto_previsoes("2026-02-01", "Zzz Resumo"), antes)

    def test_fundir_doencas_deixa_uma_versao_ativa(self):
        self._criar_doencas()
        conn = models.get_db()
        conn.execute("INSERT INTO disease_translations (display_name_en, nome_pt, germ_temp_min, germ_temp_max,"
                     " germ_ur_min, germ_molhamento_horas) VALUES ('Zzz Origem Fito', 'Zzz Origem', 10, 20, 80, 5)")
        conn.commit()
        conn.close()
        webapp._fito_sincronizar_modelos()
        origem = models.fito_modelos("Zzz Origem Fito", so_ativos=True)[0]
        models.fito_nova_versao(origem["id"], por="teste")
        self.assertTrue(models.fundir_doencas("Zzz Origem Fito", self.NOVA))
        ativos = models.fito_modelos(self.NOVA, so_ativos=True)
        self.assertEqual([(m["versao"], m["temp_min"]) for m in ativos], [(1, 18)])
        self.assertEqual(models.fito_modelos("Zzz Origem Fito"), [])
        conn = models.get_db()
        conn.execute("DELETE FROM doenca_fusoes WHERE origem_en = 'Zzz Origem Fito'")
        conn.commit()
        conn.close()

    def test_fazenda_fora_do_brasil_fica_de_fora(self):
        fora = models.create_virtual_farm("Zzz Fito Chile", -33.45, -70.66, 30, country_code="CL")
        try:
            fazendas = webapp._fito_fazendas()
            self.assertIn(self.site, fazendas)
            self.assertNotIn(fora, fazendas)
        finally:
            models.delete_virtual_farm(fora)


class InteligenciaDadosAnaliseTest(unittest.TestCase):
    """Clima historico (base de arquivo), registro de campo e analises sem/com campo (pedido do Alan, 10/12/2026)."""
    setUpClass = InteligenciaE1Test.__dict__["setUpClass"]
    setUp = InteligenciaE1Test.setUp
    _logado = InteligenciaE1Test._logado
    DOENCA = "Zzz Campo Fito"

    def tearDown(self):
        conn = models.get_db()
        conn.execute("DELETE FROM fito_clima_horario WHERE ponto_chave = ?", (f"om:{self.chave_om}",))
        conn.execute("DELETE FROM fito_registro_campo WHERE doenca_en = ?", (self.DOENCA,))
        conn.execute("DELETE FROM fito_indice_diario WHERE doenca_en = ?", (self.DOENCA,))
        conn.execute("DELETE FROM fito_inoculo_diario WHERE doenca_en = ?", (self.DOENCA,))
        conn.execute("DELETE FROM fito_modelo_doenca WHERE doenca_en = ?", (self.DOENCA,))
        conn.execute("DELETE FROM disease_translations WHERE display_name_en = ?", (self.DOENCA,))
        conn.commit()
        conn.close()
        InteligenciaE1Test.tearDown(self)

    def _doenca(self):
        conn = models.get_db()
        conn.execute("INSERT OR IGNORE INTO disease_translations (display_name_en, nome_pt, nome_cientifico, germ_temp_min,"
                     " germ_temp_max, germ_ur_min, germ_molhamento_horas) VALUES (?, 'Zzz Campo', 'Zzz sp.', 18, 28, 85, 6)",
                     (self.DOENCA,))
        conn.commit()
        conn.close()

    def test_peso_da_base_de_arquivo(self):
        url = (f"{weather_forecast.ARCHIVE_URL}?latitude=1&longitude=2&start_date=2025-10-01&end_date=2025-10-31"
               "&hourly=temperature_2m,relative_humidity_2m,precipitation,wind_direction_10m")
        self.assertAlmostEqual(weather_forecast._peso_chamada(url), 31 / 14)

    def test_clima_historico_busca_o_que_falta_uma_vez(self):
        chamadas = []

        def falso(lat, lon, ini, fim):
            chamadas.append((ini, fim))
            d, dias = date.fromisoformat(ini), []
            while d <= date.fromisoformat(fim):
                dias.append(d.isoformat())
                d += timedelta(days=1)
            return _horas(dias)
        with mock.patch.object(weather_forecast, "buscar_arquivo", side_effect=falso):
            webapp._fito_rodada(tipo="manual", disparado_por="teste", historico=True)
            fim = self.hoje - timedelta(days=6)
            esperado = (fim - date.fromisoformat(inoculo.INICIO_HISTORICO)).days + 1
            self.assertEqual(len(models.fito_dias_clima_horario()[f"om:{self.chave_om}"]), esperado)
            self.assertTrue(all((date.fromisoformat(f) - date.fromisoformat(i)).days < 31 for i, f in chamadas))
            ultimo = models.fito_processamentos(1)[0]
            self.assertEqual(ultimo["situacao"], "ok")
            self.assertEqual((ultimo["resumo"]["clima_historico_dias"], ultimo["resumo"]["clima_historico_faltam"],
                              ultimo["resumo"]["completo"]), (esperado, 0, True))
            self.assertEqual(models.fito_clima_diario(f"om:{self.chave_om}", fim=inoculo.INICIO_HISTORICO)[0]["data"],
                             inoculo.INICIO_HISTORICO)
            n = len(chamadas)
            webapp._fito_rodada(tipo="manual", disparado_por="teste", historico=True)
            self.assertEqual(len(chamadas), n)  # nada mais a buscar
        html = self._logado(models.MASTER_PRINCIPAL).get("/inteligencia").get_data(as_text=True)
        self.assertIn('id="clima-historico"', html)
        self.assertIn("completo nos", html)

    def test_clima_historico_para_no_limite_do_dia(self):
        with mock.patch.object(weather_forecast, "buscar_arquivo",
                               side_effect=weather_forecast.CotaEsgotada("limite")):
            webapp._fito_rodada(tipo="manual", disparado_por="teste", historico=True)
        ultimo = models.fito_processamentos(1)[0]
        self.assertEqual(ultimo["situacao"], "ok")
        self.assertTrue(ultimo["resumo"]["clima_historico_cota"])
        self.assertGreater(ultimo["resumo"]["clima_historico_faltam"], 0)

    def test_registro_de_campo_em_manejos(self):
        self._doenca()
        c = self._logado(models.MASTER_PRINCIPAL)
        ontem = (self.hoje - timedelta(days=1)).isoformat()
        r = c.post("/fazendas/registro-campo", data={"site_name": self.site, "doenca_en": self.DOENCA, "data": ontem,
                                                     "presente": "1", "severidade": "2,5", "talhao": "T1"})
        self.assertEqual(r.status_code, 302)
        regs = models.fito_registros_campo(self.site)
        self.assertEqual([(x["data"], x["presente"], x["severidade"], x["talhao"]) for x in regs], [(ontem, 1, 2.5, "T1")])
        html = c.get(f"/fazendas?campo={self.site}").get_data(as_text=True)
        self.assertIn("Registro de campo", html)
        self.assertIn("Zzz Campo", html)
        amanha = (self.hoje + timedelta(days=1)).isoformat()
        c.post("/fazendas/registro-campo", data={"site_name": self.site, "doenca_en": self.DOENCA, "data": amanha,
                                                 "presente": "0"})
        self.assertEqual(len(models.fito_registros_campo(self.site)), 1)
        if not models.get_user_by_username("Zzz Usuario Campo"):
            models.create_user("Zzz Usuario Campo", "x")
        u = self._logado("Zzz Usuario Campo")
        self.assertEqual(u.post("/fazendas/registro-campo", data={"site_name": self.site, "doenca_en": self.DOENCA,
                                                                  "data": ontem, "presente": "0"}).status_code, 403)
        self.assertEqual(u.post(f"/fazendas/registro-campo/{regs[0]['id']}/excluir").status_code, 403)
        c.post(f"/fazendas/registro-campo/{regs[0]['id']}/excluir")
        self.assertEqual(models.fito_registros_campo(self.site), [])

    def test_analise_pelos_esporos(self):
        from inteligencia import analise
        dia = lambda n: f"2026-01-{n:02d}"  # noqa: E731
        inoc = [{"site_name": "A", "doenca_en": "D", "data": dia(n), "origem": "leitura",
                 "media_3d": 1.0 if n <= 10 else 10.0, "status_bioscout": "Perigo" if n >= 12 else "Normal"}
                for n in range(1, 21)]
        indices_ = [{"site_name": "A", "doenca_en": "D", "data": dia(5), "iih_faixa": "Alto", "severidade_dia": 1},
                    {"site_name": "A", "doenca_en": "D", "data": dia(15), "iih_faixa": "Baixo", "severidade_dia": 0},
                    {"site_name": "A", "doenca_en": "D", "data": dia(18), "iih_faixa": "Baixo", "severidade_dia": 0}]
        r = analise.validacao_por_esporos(indices_, inoc)
        faixas = {l["nome"]: l for l in r["faixas"]}
        self.assertEqual((faixas["Alto"]["dias"], faixas["Alto"]["subiu_pct"], faixas["Alto"]["perigo_pct"]), (1, 100, 100))
        self.assertEqual((faixas["Baixo"]["dias"], faixas["Baixo"]["subiu_pct"], faixas["Baixo"]["perigo_pct"]), (1, 0, 100))
        self.assertEqual((r["todos"]["dias"], r["pares"]), (2, 1))
        self.assertEqual([l["dias"] for l in r["eventos"]], [1, 1])

    def test_validacao_com_o_campo(self):
        from inteligencia import analise
        indices_ = [{"site_name": "A", "doenca_en": "D", "data": "2026-01-07", "iih": 60, "iih_faixa": "Alto"},
                    {"site_name": "B", "doenca_en": "D", "data": "2026-01-07", "iih": 10, "iih_faixa": "Baixo"}]
        regs = [{"site_name": "A", "doenca_en": "D", "data": "2026-01-10", "presente": 1},
                {"site_name": "B", "doenca_en": "D", "data": "2026-01-10", "presente": 0},
                {"site_name": "B", "doenca_en": "D", "data": "2026-01-10", "presente": 1},
                {"site_name": "C", "doenca_en": "D", "data": "2026-01-10", "presente": 1}]
        r = analise.validacao_campo(regs, indices_)
        self.assertEqual(r["tabela"], {"acerto_presente": 1, "perdeu": 1, "alarme": 0, "acerto_ausente": 1,
                                       "sem_indice": 1})
        self.assertEqual((r["avaliados"], r["acerto_pct"]), (3, 67))

    def test_base_para_analise_csv_e_tela(self):
        self._doenca()
        webapp._fito_rodada(tipo="manual", disparado_por="teste")
        ontem = (self.hoje - timedelta(days=1)).isoformat()
        models.fito_gravar_indices([{"site_name": self.site, "doenca_en": self.DOENCA, "data": ontem, "iih": 55.5,
                                     "iih_faixa": "Alto", "pressao_inoculo": 0.8, "severidade_dia": 1}])
        models.fito_criar_registro_campo(self.site, self.DOENCA, ontem, True, severidade=3)
        c = self._logado(models.MASTER_PRINCIPAL)
        r = c.get(f"/inteligencia/base.csv?doenca={self.DOENCA}")
        self.assertEqual(r.status_code, 200)
        texto = r.get_data(as_text=True)
        self.assertTrue(texto.startswith("﻿Fazenda;Doença;Data;"))
        data_br = f"{ontem[8:10]}/{ontem[5:7]}/{ontem[0:4]}"
        linha = next(l.split(";") for l in texto.splitlines()[1:] if l.split(";")[2] == data_br)
        self.assertEqual((linha[0], linha[1], linha[2]), ("Zzz Teste Fito", "Zzz Campo",
                                                          f"{ontem[8:10]}/{ontem[5:7]}/{ontem[0:4]}"))
        self.assertIn("55,5", linha)
        self.assertEqual(linha[-2:], ["sim", "3"])
        self.assertNotEqual(self._logado("Zzz Admin Fito").get("/inteligencia/base.csv").status_code, 200)
        html = c.get(f"/inteligencia?fazenda={self.site}&doenca={self.DOENCA}").get_data(as_text=True)
        self.assertIn('id="analise"', html)
        self.assertIn("Comparação com o campo", html)


class InteligenciaE5Test(unittest.TestCase):
    """E5 (aprovada pelo Alan em 10/12/2026): aplicacoes lidas de Manejos (a tela nao muda) e protecao do fungicida
    no IIH/IRF -- 14 dias de residual (quimico e biologico), chuva >= 50 mm em 96 h corta 30%."""
    setUpClass = InteligenciaE1Test.__dict__["setUpClass"]
    setUp = InteligenciaE1Test.setUp
    _logado = InteligenciaE1Test._logado
    DOENCA = "Zzz Protecao Fito"

    def tearDown(self):
        conn = models.get_db()
        for tabela in ("fito_indice_diario", "fito_evento_infeccao", "fito_previsao_diaria", "fito_inoculo_diario",
                       "fito_modelo_doenca"):
            conn.execute(f"DELETE FROM {tabela} WHERE doenca_en = ?", (self.DOENCA,))
        conn.execute("DELETE FROM disease_translations WHERE display_name_en = ?", (self.DOENCA,))
        conn.execute("DELETE FROM farm_aplicacoes WHERE site_name = ?", (self.site,))
        conn.execute("DELETE FROM farm_plantio WHERE site_name = ?", (self.site,))
        conn.commit()
        conn.close()
        InteligenciaE1Test.tearDown(self)

    def test_converte_as_aplicacoes_de_manejos(self):
        from inteligencia import aplicacoes
        plantio = {"safra1": [{"data_plantio": "2026-10-01", "talhao": "Talhão 1"},
                              {"data_plantio": "05/10/2026", "talhao": "T2"}],
                   "safra2": [{"data_plantio": "2027-02-01", "talhao": ""}]}
        apl = {"safra1": [
            {"data_aplicacao": "17/11/2026", "talhao": "", "fungicidas_quimicos": "Fox", "fungicidas_biologicos": ""},
            {"data_aplicacao": "25DAP", "talhao": "talhao 1", "fungicidas_quimicos": "", "fungicidas_biologicos": "Serenade"},
            {"data_aplicacao": "30 DAP", "talhao": "", "fungicidas_quimicos": "Fox", "fungicidas_biologicos": ""},
            {"data_aplicacao": "R1", "talhao": "T2", "fungicidas_quimicos": "Fox", "fungicidas_biologicos": ""},
            {"data_aplicacao": "20/11/2026", "talhao": "T2", "fungicidas_quimicos": "", "fungicidas_biologicos": ""},
            {"data_aplicacao": "", "talhao": "", "fungicidas_quimicos": "", "fungicidas_biologicos": ""}],
            "safra2": [{"data_aplicacao": "DAP 10", "talhao": "", "fungicidas_quimicos": "A\nB", "fungicidas_biologicos": "C"}]}
        convertidas, falhas = aplicacoes.converter(apl, plantio)
        self.assertEqual([(a["data"], a["tipos"], a["dap"]) for a in convertidas], [
            ("2026-10-26", ["biologico"], 25), ("2026-11-17", ["quimico"], None),
            ("2027-02-11", ["quimico", "biologico"], 10)])
        self.assertEqual(convertidas[-1]["quimicos"], "A, B")
        self.assertEqual(sorted(f["origem_texto"] for f in falhas), ["20/11/2026", "30 DAP", "R1"])
        motivos = {f["origem_texto"]: f["motivo"] for f in falhas}
        self.assertIn("mais de uma data de plantio", motivos["30 DAP"])
        self.assertIn("data não reconhecida", motivos["R1"])
        self.assertIn("sem fungicida", motivos["20/11/2026"])

    def test_protecao_cai_e_chuva_corta(self):
        from inteligencia import protecao
        modelo = dict(models.FITO_PROTECAO_PADRAO)
        apl = [{"data": "2026-01-01", "tipos": ["quimico"]}]
        p = protecao.por_dia(apl, modelo, {})
        self.assertEqual((p["2026-01-01"]["protecao"], p["2026-01-08"]["protecao"]), (1.0, 0.5))
        self.assertNotIn("2026-01-15", p)
        self.assertEqual(len(p), 14)
        chuva = {f"2026-01-02T{h:02d}:00": [25, 90, 30.0, 0] for h in (8, 9)}  # 60 mm um dia depois
        p = protecao.por_dia(apl, modelo, chuva)
        self.assertEqual((p["2026-01-01"]["protecao"], p["2026-01-02"]["lavada"]), (1.0, True))
        self.assertAlmostEqual(p["2026-01-08"]["protecao"], 0.35)
        tarde = {"2026-01-06T12:00": [25, 90, 80.0, 0]}  # passou das 96 h
        self.assertFalse(protecao.por_dia(apl, modelo, tarde)["2026-01-06"]["lavada"])
        bio = protecao.por_dia([{"data": "2026-01-01", "tipos": ["biologico"]}],
                               dict(modelo, residual_biologico_dias=7), {})
        self.assertEqual(len(bio), 7)

    def test_protecao_entra_no_iih_e_no_irf(self):
        conn = models.get_db()
        conn.execute("INSERT INTO disease_translations (display_name_en, nome_pt, nome_cientifico, germ_temp_min,"
                     " germ_temp_max, germ_ur_min, germ_molhamento_horas) VALUES (?, 'Zzz Proteção', 'Zzz sp.', 15, 45,"
                     " 85, 3)", (self.DOENCA,))
        conn.commit()
        conn.close()
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        modelo = models.fito_modelos(self.DOENCA, so_ativos=True)[0]
        self.assertEqual((modelo["residual_padrao_dias"], modelo["chuva_lavagem_mm"], modelo["lavagem_horas"],
                          modelo["lavagem_corte"]), (14, 50, 96, 0.3))
        hoje = self.hoje.isoformat()
        antes = {d["data"]: d for d in models.fito_indices(self.site, self.DOENCA)}
        self.assertGreater(antes[hoje]["iih"], 0)
        previsto_antes = sum(p["irf"] for p in models.fito_previsao(self.site, self.DOENCA))
        self.assertGreater(previsto_antes, 0)
        ontem = (self.hoje - timedelta(days=2)).strftime("%d/%m/%Y")
        models.set_farm_aplicacoes(self.site, "safra1", [(ontem, "T1", "Zzz Fungicida", ""), ("R3", "", "Zzz", "")])
        webapp._fito_rodada(tipo="manual", completo=True, disparado_por="teste")
        depois = {d["data"]: d for d in models.fito_indices(self.site, self.DOENCA)}
        self.assertAlmostEqual(depois[hoje]["protecao"], round(1 - 2 / 14, 3))
        self.assertLess(depois[hoje]["iih"], antes[hoje]["iih"])
        previsao = models.fito_previsao(self.site, self.DOENCA)
        self.assertTrue(all(p["protecao"] > 0 and p["protegido"] == 1 for p in previsao))
        self.assertLess(sum(p["irf"] for p in previsao), previsto_antes)
        resumo = models.fito_processamentos(1)[0]["resumo"]
        self.assertEqual((resumo["aplicacoes"], resumo["aplicacoes_sem_data"]), (1, 1))
        html = self._logado(models.MASTER_PRINCIPAL).get(
            f"/inteligencia?fazenda={self.site}&doenca={self.DOENCA}").get_data(as_text=True)
        self.assertIn('id="aplicacoes"', html)
        self.assertIn('id="aplicacoes-sem-data"', html)
        self.assertIn("Zzz Fungicida", html)


class InteligenciaE6Test(unittest.TestCase):
    """E6 (aprovada pelo Alan em 10/12/2026; P8 = so' na tela, Master, modo sombra): regras sobre os indices,
    deduplicacao (nao repete enquanto a condicao continua, reabre se piorar) e a lista na tela Inteligência."""
    setUpClass = InteligenciaE1Test.__dict__["setUpClass"]
    DOENCA = "Zzz Alerta Fito"
    SITE = "Zzz Fazenda Alerta"

    def setUp(self):
        models.init_db()

    def tearDown(self):
        conn = models.get_db()
        conn.execute("DELETE FROM fito_alerta WHERE site_name = ?", (self.SITE,))
        for tabela in ("fito_indice_diario", "fito_previsao_diaria", "fito_inoculo_diario", "fito_evento_infeccao"):
            conn.execute(f"DELETE FROM {tabela} WHERE site_name = ?", (self.SITE,))
        conn.commit()
        conn.close()
        regras = {r["codigo"]: r for r in models.fito_regras_alerta()}
        from inteligencia.alertas import REGRAS_PADRAO
        for r in REGRAS_PADRAO:
            models.fito_atualizar_regra_alerta(r["codigo"], True, r["gravidade"], r["parametros"])
        self.assertTrue(regras)

    _logado = InteligenciaE1Test._logado

    def _dados(self, dia, irf=60, protecao_prev=0.0, iih=55, tendencias=("subindo",) * 3, protecao_hoje=0.0,
               sem_leitura=0, qualidade=None):
        d0 = date.fromisoformat(dia)
        chave = (self.SITE, self.DOENCA)
        return {
            "indices": {chave: {dia: {"iih": iih, "iih_faixa": "Alto" if iih >= 50 else "Baixo",
                                      "protecao": protecao_hoje, "qualidade": qualidade or {}}}},
            "inoculo": {chave: {(d0 - timedelta(days=k)).isoformat(): {
                "tendencia": t, "status_bioscout": "Atencao", "media_3d": 8.0, "media_7d": 4.0,
                "dias_sem_leitura": sem_leitura} for k, t in enumerate(tendencias)}},
            "eventos": {chave: [{"inicio": dia + "T00:00", "fim": dia + "T14:00", "duracao_h": 14, "severidade": 1.2}]},
            "previsao": {(self.SITE, self.DOENCA, dia): [
                {"data_alvo": (d0 + timedelta(days=k)).isoformat(), "dias_a_frente": k,
                 "irf": irf if k == 2 else 5, "irf_faixa": "Alto" if irf >= 50 and k == 2 else "Baixo",
                 "protecao": protecao_prev if k < 2 else 0.0, "favorabilidade": 50} for k in range(1, 6)]},
        }

    def test_regras(self):
        from inteligencia import alertas
        regras = models.fito_regras_alerta()
        self.assertEqual([r["codigo"] for r in regras], [r["codigo"] for r in alertas.REGRAS_PADRAO])
        dia = "2026-11-10"
        codigos = {a["regra_codigo"] for a in alertas.avaliar(dia, regras, self._dados(dia), {})}
        self.assertEqual(codigos, {"preparar_aplicacao", "infeccao_latente", "inoculo_crescente"})
        # IRF baixo, IIH baixo, inoculo subindo so' 2 dias: nada
        calmo = self._dados(dia, irf=20, iih=10, tendencias=("subindo", "subindo", "estavel"))
        self.assertEqual(alertas.avaliar(dia, regras, calmo, {}), [])
        # protegida hoje e acabando em 1 dia com IRF alto em d+2 -> proteção acabando, sem "preparar" (dia alvo
        # protegido? nao: a protecao do d+2 e' 0, entao os dois valem)
        acabando = self._dados(dia, protecao_hoje=0.5, protecao_prev=0.1, iih=10, tendencias=("estavel",))
        codigos = {a["regra_codigo"] for a in alertas.avaliar(dia, regras, acabando, {})}
        self.assertEqual(codigos, {"protecao_acabando", "preparar_aplicacao"})
        # falta de dado: 1 alerta da fazenda (doenca vazia), sem leitura e clima da reserva com estacao oficial
        falta = self._dados(dia, irf=0, iih=0, tendencias=("estavel",), sem_leitura=9,
                            qualidade={"principal": 0, "reserva": 24})
        lista = alertas.avaliar(dia, regras, falta, {self.SITE: "estacao:BR:A917"})
        self.assertEqual([(a["regra_codigo"], a["doenca_en"], a["tecnico"]) for a in lista], [("falta_dado", "", 1)])
        self.assertIn("9 dias", lista[0]["mensagem"])
        self.assertIn("reserva", lista[0]["mensagem"])
        # regra desligada nao gera
        desligadas = [dict(r, ativo=0) if r["codigo"] == "preparar_aplicacao" else r for r in regras]
        self.assertNotIn("preparar_aplicacao", {a["regra_codigo"] for a in alertas.avaliar(dia, desligadas,
                                                                                           self._dados(dia), {})})

    def _cand(self, nivel=2, msg="x"):
        return [{"site_name": self.SITE, "doenca_en": self.DOENCA, "regra_codigo": "preparar_aplicacao",
                 "gravidade": "alta", "tecnico": 0, "mensagem": msg, "nivel": nivel, "dados": {}}]

    def _meus(self):
        return [a for a in models.fito_alertas() if a["site_name"] == self.SITE]

    def test_deduplicacao(self):
        dias = [(date(2026, 11, 1) + timedelta(days=k)).isoformat() for k in range(30)]
        # 30 dias com a condicao valendo o tempo todo = 1 alerta so'
        for d in dias:
            models.fito_aplicar_alertas(d, self._cand())
        meus = self._meus()
        self.assertEqual(len(meus), 1)
        self.assertEqual((meus[0]["data"], meus[0]["data_ultima"], meus[0]["estado"]), (dias[0], dias[-1], "aberto"))
        # visto; mesmo nivel nao reabre, piorar reabre
        models.fito_marcar_alerta(meus[0]["id"], "visto", por="t")
        models.fito_aplicar_alertas("2026-12-01", self._cand())
        self.assertEqual(self._meus()[0]["estado"], "visto")
        models.fito_aplicar_alertas("2026-12-02", self._cand(nivel=3))
        a = self._meus()[0]
        self.assertEqual((a["estado"], a["reaberto"]), ("aberto", 1))
        # resolvido na mao com a condicao valendo: nao cria outro
        models.fito_marcar_alerta(a["id"], "resolvido", por="t")
        models.fito_aplicar_alertas("2026-12-03", self._cand(nivel=3))
        self.assertEqual([x["estado"] for x in self._meus()], ["resolvido"])
        # condicao acabou: resolvido pelo sistema; refazer o mesmo dia com a condicao de volta = o mesmo alerta
        models.fito_marcar_alerta(a["id"], "aberto")
        models.fito_aplicar_alertas("2026-12-04", [])
        a = self._meus()[0]
        self.assertEqual((a["estado"], a["resolvido_por"], a["condicao"]), ("resolvido", "sistema:aberto", 0))
        models.fito_aplicar_alertas("2026-12-04", self._cand(nivel=3))
        self.assertEqual([(x["estado"], x["condicao"]) for x in self._meus()], [("aberto", 1)])
        models.fito_aplicar_alertas("2026-12-04", [])
        # voltou depois = alerta novo
        models.fito_aplicar_alertas("2026-12-06", self._cand())
        self.assertEqual(len(self._meus()), 2)
        # aberto num dia e refeito sem a condicao = some
        models.fito_aplicar_alertas("2026-12-06", [])
        self.assertEqual(len(self._meus()), 1)

    def test_rodada_e_tela(self):
        from inteligencia import processamento
        hoje = webapp._hoje_cuiaba().isoformat()
        amanha = (webapp._hoje_cuiaba() + timedelta(days=2)).isoformat()
        conn = models.get_db()
        conn.execute("INSERT OR REPLACE INTO fito_indice_diario (site_name, doenca_en, data, iih, iih_faixa, protecao,"
                     " qualidade) VALUES (?, ?, ?, 10, 'Baixo', 0, '{}')", (self.SITE, self.DOENCA, hoje))
        conn.execute("INSERT OR REPLACE INTO fito_previsao_diaria (site_name, doenca_en, data_rodada, data_alvo,"
                     " dias_a_frente, irf, irf_faixa, protecao) VALUES (?, ?, ?, ?, 2, 70, 'Alto', 0)",
                     (self.SITE, self.DOENCA, hoje, amanha))
        conn.commit()
        conn.close()
        with mock.patch.object(models, "fito_ultimo_dia_indices", return_value=hoje):
            r = processamento.rodar_alertas({self.SITE: ("om:x", None)}, completo=True)
            self.assertGreaterEqual(r["alertas_novos"], 1)
            processamento.rodar_alertas({self.SITE: ("om:x", None)})  # de novo no mesmo dia: nao repete
        meus = self._meus()
        self.assertEqual([a["regra_codigo"] for a in meus], ["preparar_aplicacao"])
        self.assertIn("IRF 70", meus[0]["mensagem"])
        c = self._logado(models.MASTER_PRINCIPAL)
        html = c.get("/inteligencia").get_data(as_text=True)
        self.assertIn('id="alertas"', html)
        self.assertIn("Preparar aplicação", html)
        self.assertIn('id="regra-falta_dado"', html)
        with webapp.app.test_request_context():
            cliente = webapp._cliente_drive_da_fazenda(self.SITE)
        self.assertIn(f'data-cliente="{cliente}"', html)
        grupos = webapp._fito_alertas_por_cliente([
            {"cliente": "Sem cliente", "site_name": "a", "estado": "aberto", "gravidade": "alta"},
            {"cliente": "Grupo B", "site_name": "b", "estado": "aberto", "gravidade": "media"},
            {"cliente": "Grupo B", "site_name": "c", "estado": "resolvido", "gravidade": "alta"},
            {"cliente": "Grupo A", "site_name": "d", "estado": "visto", "gravidade": "alta"}])
        self.assertEqual([(g["cliente"], g["abertos"], g["fazendas"]) for g in grupos],
                         [("Grupo B", 1, 2), ("Grupo A", 0, 1), ("Sem cliente", 1, 1)])
        r = c.post(f"/inteligencia/alerta/{meus[0]['id']}/visto", headers={"X-Autosave": "1"})
        self.assertEqual(r.get_json()["estado"], "visto")
        self.assertEqual(self._meus()[0]["estado"], "visto")
        r = c.post("/inteligencia/regra/preparar_aplicacao", headers={"X-Autosave": "1"},
                   data={"ativo": "1", "gravidade": "media", "p_irf_min": "60", "p_protecao_max": "0,5"})
        self.assertTrue(r.get_json()["ok"])
        regra = next(x for x in models.fito_regras_alerta() if x["codigo"] == "preparar_aplicacao")
        self.assertEqual((regra["gravidade"], regra["parametros"]), ("media", {"irf_min": 60, "protecao_max": 0.5}))
        r = c.post("/inteligencia/regra/preparar_aplicacao", headers={"X-Autosave": "1"}, data={"p_irf_min": "300"})
        self.assertFalse(r.get_json()["ok"])
        admin = self._logado("Zzz Admin Fito")
        self.assertNotEqual(admin.post(f"/inteligencia/alerta/{meus[0]['id']}/resolvido").status_code, 200)
