"""Inteligencia Fitossanitaria, etapas E1 e E2 (aprovadas pelo Alan em 09/12/2026): modelo da mancha-alvo em modo sombra,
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
from inteligencia import clima_diario, inoculo  # noqa: E402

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
            self.assertEqual(models.fito_processamentos(1)[0]["resumo"]["inoculo_dias"], 2 * 16)
            c = InteligenciaE1Test._logado(self, models.MASTER_PRINCIPAL)
            html = c.get(f"/inteligencia?fazenda={site}").get_data(as_text=True)
            self.assertIn("pressão de inóculo", html)
            self.assertIn("grafico-inoculo-1", html)
            self.assertNotIn('title="As leituras mudaram', html)
            self.assertGreaterEqual(html.count('<span class="text-success">✔</span>'), 14)
        novo = models.update_virtual_farm(site, nome="Zzz Inoculo 2", lat=lat + 0.05, lon=lon + 0.05, raio_km=50)
        self.assertEqual(models.fito_inoculo(site, self.DOENCA), [])
        self.assertTrue(models.fito_inoculo(novo, self.DOENCA))
        models.delete_virtual_farm(novo)
        self.assertEqual(models.fito_inoculo(novo, self.DOENCA), [])
