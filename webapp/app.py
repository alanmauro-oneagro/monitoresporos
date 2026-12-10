"""BioScout Web -- painel movel com login e permissoes por fazenda.

Le os mesmos CSVs que o Fetch-BioScoutData.ps1 mantem -- o botao "Atualizar
dados" do painel dispara esse script em segundo plano (busca na API do
BioScout, que e' lenta -- varios minutos por causa da latencia da propria
API do BioScout, chamada site a site). O clique NAO espera o fim da busca
(evita matar o processo no meio e corromper os CSVs, algo que ja aconteceu
antes nesse projeto); a pagina volta na hora avisando que a busca comecou,
e os dados novos aparecem quando a pessoa atualizar a pagina de novo.
"""
from markupsafe import Markup
import concurrent.futures
import functools
import gzip
import io
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
import unicodedata
import zipfile
from pathlib import Path

from flask import Flask, render_template, request, redirect, url_for, flash, abort, send_file, send_from_directory, jsonify, session, g, get_template_attribute, has_app_context, has_request_context, Response, stream_with_context
from flask_compress import Compress
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user, login_required,
    current_user,
)
from werkzeug.security import check_password_hash, generate_password_hash

from datetime import datetime, timedelta, timezone

import models
import fungicida_data
import agrofit_dados
import adapar
import asaas
import data_reader
import bioscout_fetch
import export_excel
import export_pdf
import protocolo_manejo
import google_drive
import email_envio
import whatsapp
import whatsapp_cloud_api
import whatsapp_umbler
import weather_forecast
from inteligencia import alertas as fito_alertas, analise as fito_analise, aplicacoes as fito_aplicacoes, clima_diario as fito_clima, clima_historico as fito_hist, eventos as fito_eventos, inoculo as fito_inoculo, protecao as fito_protecao, modelos as fito_modelos, processamento as fito_proc
import inmet_stations
import virtual_farms
import cotacao
import sinal_celular
import ndvi_service
import countries
import dmc_stations
import estacoes_dados
import soil_service
import soilgrids_service
from data_reader import read_sites, get_dashboard_data

# Fuso horario do site: Cuiaba-MT (America/Cuiaba, UTC-4 o ano todo -- Brasil
# aboliu o horario de verao em 2019). Hospedado (Railway/Linux), o container
# roda em UTC por padrao, entao todo datetime.now() (rodape de relatorio,
# horario do envio agendado, timestamps do log de WhatsApp) apareceria 4h
# adiantado sem isso. os.environ + time.tzset() muda o fuso do PROCESSO
# inteiro (biblioteca C por baixo do datetime.now()) -- tzset() so existe em
# Linux/Mac, no Windows (dev local) fica sem efeito e usa o fuso do proprio
# Windows, que ja deve estar certo pra quem roda localmente no Brasil.
os.environ["TZ"] = "America/Cuiaba"
if hasattr(time, "tzset"):
    time.tzset()

# Fica America/Cuiaba pra TODAS as fazendas, mesmo as do Chile
# (America/Santiago) -- decisao consciente, nao esquecimento: a
# diferenca real e' so' ~0-1h (Chile tem horario de verao, o Brasil nao
# desde 2019), entao o impacto pratico e' pequeno. Afeta hora do envio
# agendado de WhatsApp (`models.get_whatsapp_send_hour`), timestamps de log e
# rodape de relatorio pra TODOS os paises igual -- nao (ainda) por
# fazenda/pais. Um ajuste fino por pais e' possivel depois se isso vier
# a importar de verdade.

WEEKDAY_LABELS = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sab", "Dom"]  # 0=Segunda ... 6=Domingo (Python date.weekday())
NDVI_OPCOES_NUVENS = (0, 3, 5, 10, 20, 30, 50, 100)  # % maximo de nuvens que a pessoa escolhe na aba NDVI
NDVI_AGENDAMENTO_COBERTURA_MAXIMA = 3  # % -- mais estrito que o preview manual (5%), pedido explicito do usuario pro envio automatico
INTERPOLACAO_SENTINEL = "__interp3__"  # valor especial de weather_station_overrides.estacao_codigo -- "media das 3 estacoes mais proximas" em vez de uma estacao so (ver _weather_coords_all/_get_weather_for_site)
WEATHER_CACHE_TTL_SECONDS = 30 * 60  # nao busca de novo na Open-Meteo antes disso, por fazenda
WEATHER_FALHA_BACKOFF_SECONDS = 5 * 60  # busca que falhou (timeout, 429...) so' tenta de novo depois disso -- senao cada pagina esperava o timeout de novo
NDVI_PREVIEW_TTL_SECONDS = 30 * 60  # pre-visualizacao de NDVI expira sozinha se ninguem confirmar/descartar
DADOS_AVISO_DIAS = 7  # ate isso = verde (ok); acima = aviso (amarelo)
DADOS_BLOQUEIO_DIAS = 15  # acima disso (16+ dias) = vermelho, WhatsApp/PDF/copia da recomendacao viram so' clima (sem doenca)
CULTURA_TODOS = "Todos"  # valor especial do seletor "Cultura atual" -- mostra toda doenca, sem filtrar pela matriz (ver _filter_cards_by_cultura)
SENHA_TEMPORARIA_VALIDADE_MINUTOS = 30  # "Esqueci a senha" -- ver models.set_user_temp_password/rota esqueci_senha
ESQUECI_SENHA_COOLDOWN_SEGUNDOS = 5 * 60  # nao reenvia WhatsApp pro mesmo usuario antes disso -- protege o numero dele de spam e o bridge de abuso
_esqueci_senha_ultima_solicitacao = {}  # {username.lower(): datetime} -- em memoria, mesmo padrao do _weather_cache


def _dias_sem_leitura(cards):
    """Dias desde a leitura mais recente entre TODOS os cartoes da fazenda
    (nao so os que estao em Atencao/Perigo) -- usado pra saber se a
    estacao fisica parou de mandar dado novo pra API do BioScout,
    independente do status de cada doenca no momento."""
    if not cards:
        return None
    ultima = max(datetime.strptime(c["data"], "%Y-%m-%d").date() for c in cards)
    return (datetime.now().date() - ultima).days


_BLOQUEIO_LIBERADO_KEY = "bloqueio_liberado"


def _bloqueios_liberados():
    """{site: data da ultima leitura quando foi reativada} -- fazenda sem
    leitura ha mais de DADOS_BLOQUEIO_DIAS que o Alan reativou na tela
    Fazendas ocultas. Vale so' enquanto nao chegar leitura mais nova que
    essa: com leitura nova a liberacao perde efeito (se ficar velha de
    novo, volta a bloquear). Cache por requisicao."""
    val = getattr(g, "_bloqueios_liberados", None)
    if val is None:
        try:
            val = json.loads(models.get_setting(_BLOQUEIO_LIBERADO_KEY) or "{}")
        except ValueError:
            val = {}
        g._bloqueios_liberados = val
    return val


def _nivel_dados_site(site, cards):
    """`_nivel_dados_defasados` da fazenda, respeitando a reativacao manual
    (ver `_bloqueios_liberados`): reativada vira so' 'atencao'."""
    nivel = _nivel_dados_defasados(_dias_sem_leitura(cards))
    if nivel == "bloqueado" and cards:
        liberada_ate = _bloqueios_liberados().get(site)
        if liberada_ate and max(c["data"] for c in cards) <= liberada_ate:
            return "atencao"
    return nivel


def _nivel_dados_defasados(dias_sem_leitura):
    """None (ok), 'atencao' (mostra aviso) ou 'bloqueado' (dado de doenca
    velho demais pra confiar -- WhatsApp/PDF/copia da recomendacao caem
    pro relatorio SO' de clima, ver `_send_site_whatsapp`/
    `recommendation_pdf`) de acordo com `dias_sem_leitura`."""
    if dias_sem_leitura is None:
        return None
    if dias_sem_leitura > DADOS_BLOQUEIO_DIAS:
        return "bloqueado"
    if dias_sem_leitura > DADOS_AVISO_DIAS:
        return "atencao"
    return None


def _coords_all():
    """Coordenadas de TODAS as fazendas, reais + virtuais/estimadas (ver
    virtual_farms.py) -- usado sempre que precisar plotar no mapa ou
    achar a estacao INMET/clima mais perto de um "site" qualquer,
    independente dele ser uma estacao de verdade ou um ponto estimado."""
    coords = dict(data_reader.read_site_coordinates())
    for vf in models.get_all_virtual_farms():
        coords[vf["site_name"]] = (vf["lat"], vf["lon"])
    return coords


def _sites_ativos_para_admin():
    """Fazendas (reais do CSV + virtuais) que o admin deve enxergar,
    excluindo as desativadas (`models.get_deactivated_site_names`) --
    substitui o sentinel `permitted=None` nos lugares que hoje mostram
    "tudo" pro admin (Painel, Mapa, Graficos, Recomendacoes, NDVI,
    Envios, Exportar). `fazendas()` (Manejos) e' a UNICA excecao de
    proposito -- continua mostrando fazenda desativada tambem, pra' dar
    pra' reativar."""
    return (set(read_sites()) | models.virtual_farm_site_names()) - models.get_deactivated_site_names()


def _cards_by_site_all(permitted, translations):
    """cards_by_site real (`get_dashboard_data`) + uma entrada por
    fazenda virtual/estimada, calculada na hora por interpolacao (IDW)
    das fazendas reais dentro do raio dela -- pra fazenda virtual se
    comportar como uma fazenda de verdade em qualquer tela (Painel,
    Mapa, Recomendacoes). `permitted=None` (admin) ve tudo; senao so o
    que estiver na lista. A interpolacao sempre usa a base de fazendas
    reais INTEIRA como entrada (nao so as permitidas), pra nao dar
    estimativa incompleta so porque o usuario nao tem acesso a alguma
    fazenda vizinha -- so o resultado final (o numero estimado) e'
    exposto, nunca o dado bruto da fazenda real por tras."""
    cards_reais_todos = get_dashboard_data(None, translations)
    coords_reais = data_reader.read_site_coordinates()
    resultado = {}
    for site, cards in cards_reais_todos.items():
        if permitted is None or site in permitted:
            resultado[site] = cards
    for vf in models.get_all_virtual_farms():
        if permitted is not None and vf["site_name"] not in permitted:
            continue
        if vf.get("tipo") == "clima":
            continue  # ponto so' de clima -- nunca tem card de doenca (ver mapa_interpolado)
        cards, _ = virtual_farms.interpolar_cards(vf["lat"], vf["lon"], vf["raio_km"], cards_reais_todos, coords_reais)
        if cards:
            resultado[vf["site_name"]] = cards
    return resultado


def _resolve_site_cards(site, translations):
    """Cards de UM site so -- se for fazenda virtual, interpola das
    fazendas reais dentro do raio; senao busca normal
    (`get_dashboard_data`). Usado pelo envio de WhatsApp, que trabalha
    fazenda por fazenda."""
    vf = models.get_virtual_farm(site)
    if vf is None:
        return get_dashboard_data({site}, translations).get(site, [])
    if vf.get("tipo") == "clima":
        return []  # ponto so' de clima -- nunca tem card de doenca (ver mapa_interpolado)
    cards_reais_todos = get_dashboard_data(None, translations)
    coords_reais = data_reader.read_site_coordinates()
    cards, _ = virtual_farms.interpolar_cards(vf["lat"], vf["lon"], vf["raio_km"], cards_reais_todos, coords_reais)
    return cards


_weather_cache = {}  # site_name -> (timestamp, latlon, dados)
_ndvi_preview_cache = {}  # site_name -> (timestamp, {"imagem":..., "data":..., "cobertura_nuvens":...})


def _rotulo_estacao_clima(site, latlon):
    """Cidade/UF (regiao) pra mostrar como referencia do clima de uma
    fazenda -- so' rotulo, o valor numerico do clima sempre vem da
    Open-Meteo. Usa a estacao REALMENTE escolhida em
    `weather_station_overrides` quando houver, pra o nome mostrado no
    relatorio NUNCA divergir do que a aba Fazendas/Alertas Clima marca
    como selecionado -- antes recalculava "estacao mais proxima dessa
    coordenada" de novo aqui, que podia devolver um nome DIFERENTE do
    escolhido quando o catalogo tem mais de uma estacao bem perto uma da
    outra (bug real relatado: estacao marcada como Diamantino, relatorio
    mostrando outro nome). So' cai pra "mais proxima da coordenada" (via
    `estacao_mais_proxima`, so' INMET/Brasil) quando a fazenda usa a
    coordenada propria (sem override) -- ai' e' so' referencia
    geografica mesmo, nao uma escolha do cliente pra' repetir."""
    escolha = models.get_all_weather_station_overrides().get(site)
    if escolha and escolha["codigo"]:
        provider = countries.get_country(escolha["country_code"])["station_provider"]
        estacao = next(
            (e for e in provider.get_estacoes() if e["codigo"] == escolha["codigo"]), None
        )
        if estacao:
            return estacao["cidade"], estacao["uf"]
    estacao = inmet_stations.estacao_mais_proxima(*latlon)
    return (estacao["cidade"], estacao["uf"]) if estacao else (None, None)


def _get_weather_for_site(site, coords):
    """Cache simples em memoria por fazenda -- evita bater na Open-Meteo a
    cada carregamento da pagina de Recomendacoes. Alem do clima em si,
    marca de onde veio (`fonte`) e a cidade/UF de referencia
    (`cidade`/`uf`, ver `_rotulo_estacao_clima`). O cache guarda TAMBEM o
    `latlon` que gerou aquele dado -- nao so' tempo decorrido -- pra um
    chamador que (por engano, ex. bug ja visto em `graficos_dados`)
    passar a coordenada ERRADA de uma fazenda (a propria em vez da
    estacao escolhida em `weather_station_overrides`, ver
    `_weather_coords_all`) nunca "vazar" esse dado errado pros chamadores
    CORRETOS -- cada combinacao (site, latlon) tem sua propria entrada
    logica, uma simplesmente nao invalida a outra."""
    latlon = coords.get(site)
    if not latlon:
        return None
    cached = _weather_cache.get(site)
    now = time.time()
    if cached and cached[1] == latlon:
        ttl = WEATHER_CACHE_TTL_SECONDS if cached[2] else WEATHER_FALHA_BACKOFF_SECONDS
        if now - cached[0] < ttl:
            return cached[2]
    if latlon[0] == INTERPOLACAO_SENTINEL:
        # "Interpolacao das 3 estacoes mais proximas" (ver _weather_coords_all)
        # -- `latlon` aqui NAO e' uma coordenada, e' (SENTINEL, "pais:codigo" x3).
        estacoes_info = []
        for par in latlon[1:]:
            country_code, codigo = par.split(":", 1)
            provider = countries.get_country(country_code)["station_provider"]
            estacao = next((e for e in provider.get_estacoes() if e["codigo"] == codigo), None)
            if estacao:
                estacoes_info.append(estacao)
        data = weather_forecast.get_weather_forecast_interpolado([(e["lat"], e["lon"]) for e in estacoes_info])
        if data:
            nomes = ", ".join(f"{e['cidade']}/{e['uf']}" for e in estacoes_info)
            data["cidade"] = f"Media de {len(estacoes_info)} estacoes: {nomes}"
            data["uf"] = None
            data["fonte"] = "Open-Meteo (media de estacoes proximas)"
        _weather_cache[site] = (now, latlon, data)
        return data
    data = weather_forecast.get_weather_forecast(*latlon)
    if data:
        data["cidade"], data["uf"] = _rotulo_estacao_clima(site, latlon)
        data["fonte"] = data.get("fonte_previsao", "Open-Meteo")
    data = _aplicar_leitura_estacao_oficial(site, data, latlon)
    _weather_cache[site] = (now, latlon, data)
    return data


def _estacao_oficial_do_site(site):
    """(country_code, codigo, uf) da estacao de referencia escolhida pra'
    fazenda (`weather_station_overrides`), so' quando o pais dela tem
    integracao de DADOS medidos (`estacoes_dados.configurado`) -- None
    caso contrario. Na opcao "interpolacao das 3 estacoes", a mais perto."""
    escolha = models.get_all_weather_station_overrides().get(site)
    if not escolha or not escolha["codigo"]:
        return None
    if escolha["codigo"] == INTERPOLACAO_SENTINEL:
        # "Interpolacao das 3 estacoes": pro dado MEDIDO usa a mais perto
        # das 3 (pedido do usuario, 15/10/2026). A previsao continua sendo
        # a media das 3 (`_get_weather_for_site`).
        latlon = _coords_all().get(site)
        if not latlon:
            return None
        pais = models.get_all_site_countries().get(site, countries.DEFAULT_COUNTRY)
        proximas = countries.estacoes_mais_proximas_global(*latlon, pais, n=1)
        if not proximas or not estacoes_dados.configurado(proximas[0]["country_code"]):
            return None
        mais_perto = proximas[0]
        if mais_perto["country_code"] == "CL":
            escolha = {"codigo": mais_perto["codigo"], "country_code": "CL"}
        else:
            return (mais_perto["country_code"], mais_perto["codigo"], mais_perto.get("uf"))
    if not estacoes_dados.configurado(escolha["country_code"]):
        return None
    provider = countries.get_country(escolha["country_code"])["station_provider"]
    estacao = next((e for e in provider.get_estacoes() if e["codigo"] == escolha["codigo"]), None)
    if escolha["country_code"] == "CL":
        # Dado medido da DMC so' existe pra estacao AUTOMATICA (EMA) -- se a
        # de referencia e' manual/desativada, usa a EMA em servico mais perto.
        automaticas = {e["codigo"] for e in dmc_stations.estacoes_automaticas()}
        if automaticas and escolha["codigo"] not in automaticas:
            latlon = (estacao["lat"], estacao["lon"]) if estacao else _coords_all().get(site)
            ema = dmc_stations.automatica_mais_proxima(*latlon) if latlon else None
            return ("CL", ema["codigo"], None) if ema else None
    return (escolha["country_code"], escolha["codigo"], (estacao or {}).get("uf"))


def _aplicar_leitura_estacao_oficial(site, data, latlon):
    """Troca o clima "agora"/ultimas 24h (Open-Meteo) pelo MEDIDO na
    estacao oficial da fazenda, quando o pais tem integracao e a estacao
    mandou leitura nas ultimas 6h. A previsao continua da Open-Meteo.
    Se a Open-Meteo falhou (data None), ainda devolve a leitura medida,
    so' sem previsao."""
    estacao = _estacao_oficial_do_site(site)
    if not estacao:
        return data
    orgao = weather_forecast.fonte_estacao(estacao[0], estacao[1]) or {"BR": "INMET", "CL": "DMC", "AR": "SMN"}.get(estacao[0], "estacao oficial")
    fonte_previsao = (data or {}).get("fonte_previsao", "Open-Meteo")
    previsao_orgao = weather_forecast.previsao_estacao(estacao[0], estacao[1])
    if previsao_orgao:
        if not data:
            data = {"previsao_5_dias": [], "previsao_horaria_por_dia": {}}
            data["cidade"], data["uf"] = _rotulo_estacao_clima(site, latlon)
        _aplicar_previsao_orgao(data, previsao_orgao)
        fonte_previsao = orgao
    ultimas = weather_forecast.ultimas_24h_estacao(*estacao)
    leitura_recente = ultimas and datetime.fromisoformat(ultimas[-1]["hora"]) >= _agora_cuiaba_dt().replace(tzinfo=None) - timedelta(hours=6)
    if leitura_recente:
        if not data:
            data = {"previsao_5_dias": [], "previsao_horaria_por_dia": {}}
            data["cidade"], data["uf"] = _rotulo_estacao_clima(site, latlon)
        ultima = ultimas[-1]
        data.update({
            "temperatura_atual": ultima["temp"],
            "umidade_atual": ultima["umidade"],
            "chuva_atual_mm": ultima["chuva"],
            "chuva_24h_mm": round(sum(h["chuva"] or 0 for h in ultimas), 1) if any(h["chuva"] is not None for h in ultimas) else data.get("chuva_24h_mm"),
            "ultimas_24h": ultimas,
        })
    if data and (leitura_recente or previsao_orgao):
        leitura_fonte = f"{orgao} (estacao)" if leitura_recente else "Open-Meteo"
        data["fonte"] = f"Leitura: {leitura_fonte} / Previsao: {fonte_previsao}"
    return data


def _aplicar_previsao_orgao(data, previsao):
    """Troca a previsao (Open-Meteo) pela do orgao nacional -- hoje so' o
    SMN, de 3 em 3 horas, com temperatura e chuva mas SEM umidade. Cada
    ponto de 3h vira 3 horas (chuva dividida entre elas); a umidade de
    cada hora vem da previsao horaria da Open-Meteo quando ela existir,
    senao fica None (o risco de infeccao entao so' considera a chuva)."""
    umidade_open_meteo = {
        p["hora"]: p.get("umidade")
        for pontos in (data.get("previsao_horaria_por_dia") or {}).values() for p in pontos
    }
    agora = _agora_cuiaba_dt().replace(tzinfo=None).strftime("%Y-%m-%dT%H:00")
    hoje = agora[:10]
    por_dia = {}
    for hora_iso in sorted(previsao):
        temp, chuva = previsao[hora_iso]
        base = datetime.fromisoformat(hora_iso)
        for i in range(3):
            h = (base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00")
            if h <= agora:
                continue
            por_dia.setdefault(h[:10], []).append({
                "hora": h, "temp": temp, "umidade": umidade_open_meteo.get(h),
                "chuva": round((chuva or 0) / 3, 2),
            })
    nuvens_open_meteo = {d["data"]: d.get("nuvens_pct") for d in data.get("previsao_5_dias") or []}
    dias_open_meteo = {d["data"]: d for d in data.get("previsao_5_dias") or []}
    previsao_5_dias = []
    for dia in sorted(d for d in por_dia if d > hoje)[:5]:
        pontos = [previsao[h] for h in previsao if h[:10] == dia]
        previsao_5_dias.append({
            "data": dia,
            "chuva_mm": round(sum(p[1] or 0 for p in pontos), 1),
            "temp_max": max(p[0] for p in pontos),
            "temp_min": min(p[0] for p in pontos),
            "nuvens_pct": nuvens_open_meteo.get(dia),
            "chuva_prob": dias_open_meteo.get(dia, {}).get("chuva_prob"),
            "vento_dir": dias_open_meteo.get(dia, {}).get("vento_dir"),
            "vento_kmh": dias_open_meteo.get(dia, {}).get("vento_kmh"),
        })
    data["previsao_horaria_por_dia"] = por_dia
    data["previsao_5_dias"] = previsao_5_dias


_historico_horario_cache = {}  # (lat, lon, inicio, fim) -> (timestamp, {dia: [horas]})


def _historico_horario_open_meteo(latlon, inicio, fim):
    """`weather_forecast.get_historico_horario` com cache em memoria
    (mesmo TTL/backoff de `_get_weather_for_site`)."""
    chave = (latlon[0], latlon[1], inicio, fim)
    cached = _historico_horario_cache.get(chave)
    now = time.time()
    if cached:
        ttl = WEATHER_CACHE_TTL_SECONDS if cached[1] else WEATHER_FALHA_BACKOFF_SECONDS
        if now - cached[0] < ttl:
            return cached[1]
    por_dia = weather_forecast.get_historico_horario(latlon[0], latlon[1], inicio, fim)
    if len(_historico_horario_cache) > 500:
        _historico_horario_cache.clear()
    _historico_horario_cache[chave] = (now, por_dia)
    return por_dia


def _completar_clima_horario(hourly_lookup, device_by_site, sites, dias):
    """Copia de `hourly_lookup` com os dias que faltam preenchidos pelo
    clima horario de FONTE EXTERNA da fazenda, chaveado pelo device dela.
    Clima nunca vem do BioScout (decisao do usuario, 16/10/2026 -- o
    clima de la' e' modelo, nao sensor; ver
    .claude/memory/oneagro_clima_bioscout_modelo.md): os chamadores
    passam `hourly_lookup` vazio. Ordem de preferencia: estacao oficial
    da fazenda (`_estacao_oficial_do_site`, pais com integracao de dados
    medidos) > Open-Meteo na coordenada de clima da fazenda
    (`_weather_coords_all`, mesma estacao de referencia do resto do site)."""
    if not dias:
        return hourly_lookup
    coords_clima = _weather_coords_all()
    coords_proprias = None
    pendentes = {}
    dias_faltando = set()
    hoje = _hoje_cuiaba().isoformat()
    completo = dict(hourly_lookup)
    for site in sites:
        device = device_by_site.get(site)
        faltando = [d for d in dias if not completo.get((device, d))] if device else []
        if not faltando:
            continue
        estacao = _estacao_oficial_do_site(site)
        if estacao:
            por_dia = weather_forecast.horas_estacao_por_dia(*estacao, min(faltando), max(faltando))
            for dia in faltando:
                if por_dia.get(dia):
                    completo[(device, dia)] = por_dia[dia]
            faltando = [d for d in faltando if not completo.get((device, d))]
            if not faltando:
                continue
        latlon = coords_clima.get(site)
        if latlon and latlon[0] == INTERPOLACAO_SENTINEL:
            if coords_proprias is None:
                coords_proprias = _coords_all()
            latlon = coords_proprias.get(site)
        if latlon:
            pendentes[device] = latlon
            dias_faltando.update(faltando)
    dias_faltando = {d for d in dias_faltando if d <= hoje}
    if not pendentes or not dias_faltando:
        return completo
    inicio, fim = min(dias_faltando), max(dias_faltando)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        resultados = dict(zip(
            pendentes,
            executor.map(lambda ll: _historico_horario_open_meteo(ll, inicio, fim), pendentes.values()),
        ))
    for device, por_dia in resultados.items():
        for dia, horas in por_dia.items():
            if not completo.get((device, dia)):
                completo[(device, dia)] = horas
    return completo


def _prefetch_weather(sites, coords):
    """Busca o clima (Open-Meteo) de varias fazendas em PARALELO, so' pra'
    aquecer `_weather_cache` -- `_get_weather_for_site` sozinho busca uma
    fazenda de cada vez (rede, ~1-1.5s cada); numa pagina com varias
    fazendas (ex.: Manejo Safra, ~9 fazendas) isso somava alguns
    segundos de espera SEQUENCIAL toda vez que o cache de 30min expirava.
    So' preenche o cache; quem chama continua usando
    `_get_weather_for_site` normalmente depois (ja' encontra tudo
    pronto). Fazenda que ja' estava com cache valido nao gera chamada de
    rede nova (o proprio `_get_weather_for_site` confere isso)."""
    pendentes = [s for s in sites if coords.get(s)]
    if not pendentes:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda s: _get_weather_for_site(s, coords), pendentes))

def _weather_coords_all():
    """Coordenada usada pra buscar a previsao (Open-Meteo) de cada site --
    usa a estacao oficial (INMET ou DMC, conforme o pais da escolha)
    escolhida em `weather_station_overrides` quando houver -- por padrao
    ja' e' a mais proxima, escolhida sozinha por `_auto_detectar_estacoes_novas`
    assim que a fazenda aparece, mas o cliente pode trocar (aba Fazendas/
    Alertas Clima) por outra estacao ou pela coordenada da propria
    fazenda (`_coords_all`), reservada pra quem tem estacao meteorologica
    propria."""
    coords = _coords_all()
    overrides = models.get_all_weather_station_overrides()
    if not overrides:
        return coords
    catalogos = {}
    resultado = dict(coords)
    site_countries = None
    for site, escolha in overrides.items():
        if site not in resultado:
            continue
        if escolha["codigo"] == INTERPOLACAO_SENTINEL:
            # "Interpolacao das 3 estacoes mais proximas" -- nao e' uma
            # coordenada de verdade, e' um marcador que `_get_weather_for_site`
            # reconhece pra' buscar e MEDIAR as 3 (ver weather_forecast.
            # get_weather_forecast_interpolado). Recalculado a partir do
            # pais REAL da fazenda (nao do country_code guardado no
            # override, que nao tem sentido pra' esse sentinel). Sem
            # nenhuma estacao por perto (pais sem catalogo ainda), cai de
            # volta pra' coordenada da propria fazenda -- mesma
            # degradacao graciosa de sempre.
            if site_countries is None:
                site_countries = models.get_all_site_countries()
            pais = site_countries.get(site, countries.DEFAULT_COUNTRY)
            estacoes = countries.estacoes_mais_proximas_global(*resultado[site], pais, n=3)
            if estacoes:
                # "pais:codigo" por estacao (mesma convencao ja usada no
                # radio da tela, ver save_weather_station_override) -- nao
                # da' pra assumir que as 3 sao sempre do mesmo provedor
                # (fazenda perto de fronteira pode misturar paises).
                resultado[site] = (INTERPOLACAO_SENTINEL,) + tuple(
                    f"{e['country_code']}:{e['codigo']}" for e in estacoes
                )
            continue
        code = escolha["country_code"]
        if code not in catalogos:
            provider = countries.get_country(code)["station_provider"]
            catalogos[code] = {e["codigo"]: e for e in provider.get_estacoes()}
        estacao = catalogos[code].get(escolha["codigo"])
        if estacao:
            resultado[site] = (estacao["lat"], estacao["lon"])
    return resultado


def _load_or_create_secret_key():
    if "BIOSCOUT_WEB_SECRET" in os.environ:
        return os.environ["BIOSCOUT_WEB_SECRET"]
    key_path = Path(__file__).parent / "secret_key.bin"
    if key_path.exists():
        return key_path.read_bytes()
    key = os.urandom(32)
    key_path.write_bytes(key)
    return key


app = Flask(__name__)
app.secret_key = _load_or_create_secret_key()
app.jinja_env.filters["data_br"] = models.fmt_data_br
app.jinja_env.filters["telefone_br"] = models.fmt_telefone_br
app.jinja_env.globals["uso_open_meteo"] = lambda: f"{weather_forecast.uso_hoje():,}".replace(",", ".")


def _dinheiro(valor, simbolo="R$"):
    """"R$ 1.234,50" / "U$ 20,00"."""
    texto = f"{float(valor or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{simbolo} {texto}"


def _preco_plano(plano):
    """Preco pra mostrar: "R$ 49,90", ou "U$ 20,00 (≈ R$ 110,03)" pro plano
    em dolar (cobrado em reais pela cotacao do dia -- pedido do Alan,
    07/11/2026)."""
    texto = _dinheiro(plano["valor"], plano.get("simbolo") or "R$")
    if plano.get("moeda") == "USD" and plano["valor"] > 0:
        reais = cotacao.em_reais(plano["valor"])
        if reais is not None:
            texto += f" (≈ {_dinheiro(reais)})"
    return texto


def _parcelas_plano(plano, area_ha=None):
    """Quadro de preco dos cartoes de plano (pedidos do Alan, 08/11/2026):
    parcelas em destaque; em U$ o ≈ R$ da parcela; o total por ultimo; e,
    com a area plantada total, "R$ X por ha/ano". Mesmo HTML que o
    `precoHtml` do cadastro monta ao digitar (solicitar_acesso.html)."""
    simbolo = plano.get("simbolo") or "R$"
    cot = cotacao.dolar() if plano.get("moeda") == "USD" else None
    linhas = [Markup('<div class="preco-parcela"><span class="preco-n">{}x de</span> {}</div>').format(
        plano["parcelas"], _dinheiro(plano["valor_parcela"], simbolo))]
    total_brl = plano["valor"] if plano.get("moeda") != "USD" else (plano["valor"] * cot["valor"] if cot else None)
    if plano.get("moeda") == "USD" and cot:
        linhas.append(Markup('<div class="preco-sub">≈ {} por parcela</div>').format(_dinheiro(plano["valor_parcela"] * cot["valor"])))
        linhas.append(Markup('<div class="preco-sub">Total {} · ≈ {}</div>').format(_dinheiro(plano["valor"], simbolo), _dinheiro(total_brl)))
    else:
        linhas.append(Markup('<div class="preco-sub">Total {}</div>').format(_dinheiro(plano["valor"], simbolo)))
    if area_ha and total_brl:
        linhas.append(Markup('<div class="preco-ha">{} por ha/ano</div>').format(_dinheiro(total_brl / float(area_ha))))
    return Markup('<div class="preco-box">{}</div>').format(Markup("").join(linhas))


app.jinja_env.filters["dinheiro"] = _dinheiro
app.jinja_env.filters["parcelas_plano"] = _parcelas_plano
app.jinja_env.filters["preco_plano"] = _preco_plano

# A aba Fungicidas (autosave) manda o form inteiro (todas as doencas) a
# cada edicao -- com os checkboxes de "Registrado para" (uma por
# cultura x item quimico) e o minimo de 4 linhas em Biologicos, passa
# facil de 1000 campos, o limite padrao do Werkzeug 3.1+ (RequestEntityTooLarge/413).
# Flask 3.0 nao expoe isso via app.config ainda, entao ajusta direto na
# classe de request.
app.request_class.max_form_parts = 20_000

# Sem limite, um upload de KML/shapefile grande (ou malicioso) e' lido
# inteiro em memoria (ver save_ndvi_area / parse_shapefile_zip) -- no
# Railway isso pode derrubar o processo inteiro. 25MB cobre folgado um
# shapefile de contorno de fazenda real (que normalmente fica na casa dos
# KB/poucos MB).
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024


class _Request(app.request_class):
    # Excecao escopada: o arquivo do Agrofit (CSV de produtos formulados)
    # passa bem de 25MB.
    @property
    def max_content_length(self):
        if self.path == "/admin/fungicidas/agrofit-enviar":
            return 600 * 1024 * 1024
        if self.path in ("/admin/restaurar-backup", "/qap/primeiro-acesso"):
            return 300 * 1024 * 1024
        return super().max_content_length


app.request_class = _Request

# Ambiente de teste do Railway (Environment "QAP", plano de migracao no
# CLAUDE.md) -- o Railway preenche RAILWAY_ENVIRONMENT_NAME sozinho.
AMBIENTE_QAP = os.environ.get("RAILWAY_ENVIRONMENT_NAME", "").strip().lower() == "qap"


@app.context_processor
def _inject_ambiente_qap():
    return {"ambiente_qap": AMBIENTE_QAP}

# Sem isso, arquivo estatico (logo, icones, rodovias_br.json) so' ganha
# Cache-Control condicional (ETag/Last-Modified) -- ainda precisa de uma
# ida-e-volta ao servidor toda vez pra confirmar que nao mudou. Com
# max-age, o navegador usa a copia local direto por 12h sem nem perguntar.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 43200
# ?v= nos .js do static: o navegador guarda 12h (linha acima), e sem isso
# continuava com a versao antiga do arquivo depois de um deploy.
app.jinja_env.globals["versao_estaticos"] = int(time.time())

# Paginas (Manejos/Fungicidas ~400-500KB de HTML) e GeoJSON/rodovias
# (1.5-4MB cada) iam sem compressao nenhuma -- gzip/brotli reduz ~10x.
app.config["COMPRESS_MIMETYPES"] = [
    "text/html", "text/css", "text/javascript", "application/javascript",
    "application/json", "application/geo+json", "image/svg+xml",
]
Compress(app)


@app.after_request
def _no_cache(response):
    """Sem isso, o botao 'voltar' do navegador depois de 'Sair' mostra a
    pagina anterior direto do cache local, sem pedir login de novo. So se
    aplica as paginas/rotas dinamicas -- arquivos estaticos (JS, CSS,
    rodovias_br.json etc, servidos por send_static_file) nao tem dado de
    sessao e ficam de fora, senao o navegador tem que rebaixar tudo de novo
    a cada carregamento de pagina (pesava bastante no Mapa/Mapa Interpolado,
    que carregam ~2MB de rodovias). Tambem fica de fora qualquer rota que ja
    tenha definido seu proprio Cache-Control (ex. imagem_ndvi_historico,
    imutavel por id -- ver a rota)."""
    if request.endpoint == "static":
        return response
    # send_file poe sozinho o "public, max-age" de 12 h do SEND_FILE_MAX_AGE_DEFAULT (pensado pros
    # estaticos) tambem nos arquivos GERADOS na hora (PDF do relatorio, guia de manejo, Excel, backup):
    # o navegador reabria o arquivo antigo por 12 h (pedido do Alan, 15/11/2026). So' respeita o
    # Cache-Control que a propria rota escolheu.
    padrao_send_file = f"public, max-age={app.config['SEND_FILE_MAX_AGE_DEFAULT']}"
    if response.headers.get("Cache-Control") not in (None, padrao_send_file):
        return response
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


# Personalizacoes de tela salvas na conta (pedido do usuario, 16/10/2026)
# -- antes ficavam so' no navegador (localStorage), sem acompanhar a pessoa
# em outro aparelho e misturando quem usa o mesmo computador.
PREFERENCIAS_PERMITIDAS = {"graficos_filtros", "rec_abertas", "rec_formatos", "mapa_chuva"}


@app.context_processor
def _inject_user_prefs():
    if not current_user.is_authenticated:
        return {"user_prefs": {}}
    prefs = getattr(g, "_user_prefs", None)
    if prefs is None:
        prefs = g._user_prefs = models.get_user_prefs(int(current_user.id))
    return {"user_prefs": prefs}


@app.route("/preferencias", methods=["POST"])
@login_required
def salvar_preferencia():
    corpo = request.get_json(silent=True) or {}
    chave = corpo.get("chave")
    if chave not in PREFERENCIAS_PERMITIDAS or "valor" not in corpo:
        abort(400)
    if len(json.dumps(corpo["valor"])) > 8000:
        abort(413)
    models.set_user_pref(int(current_user.id), chave, corpo["valor"])
    return jsonify({"ok": True})

FETCH_SCRIPT = Path(__file__).parent.parent / "Fetch-BioScoutData.ps1"
POWERSHELL_EXE = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SPORE_CSV = data_reader.DATA_DIR / "spore_counts.csv"
ULTIMA_BUSCA_MARCA = data_reader.DATA_DIR / ".ultima_busca_bioscout"
AUTO_REFRESH_MAX_AGE_SECONDS = 15 * 60  # se os dados tiverem mais que isso, atualiza sozinho ao abrir a pagina
BIOSCOUT_USERNAME = os.environ.get("BIOSCOUT_USERNAME")
BIOSCOUT_PASSWORD = os.environ.get("BIOSCOUT_PASSWORD")

_fetch_lock = threading.Lock()
_fetch_state = {"running": False, "last_error": None, "pct": None, "sem_permissao": []}


def _fetch_configured():
    """True se tem algum jeito de buscar dados novos: credenciais em
    variavel de ambiente (funciona em qualquer lugar, inclusive no site
    hospedado) ou o script PowerShell local (so existe no Windows, onde
    roda o `bioscout_cred.xml`)."""
    return bool(BIOSCOUT_USERNAME and BIOSCOUT_PASSWORD) or Path(POWERSHELL_EXE).exists()


def _run_fetch_in_background():
    try:
        sem_permissao = []
        if BIOSCOUT_USERNAME and BIOSCOUT_PASSWORD:
            erros = bioscout_fetch.fetch_recent(
                data_reader.DATA_DIR, BIOSCOUT_USERNAME, BIOSCOUT_PASSWORD, log=lambda msg: None,
                progresso=lambda pct: _fetch_state.update(pct=int(pct * 0.85)), sem_permissao=sem_permissao,
            )
            error = "; ".join(erros)[:300] if erros else None
        else:
            result = subprocess.run(
                [POWERSHELL_EXE, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(FETCH_SCRIPT), "-SkipExtras"],
                capture_output=True, text=True,
            )
            error = None if result.returncode == 0 else (result.stderr[-300:] or result.stdout[-300:])
        try:
            _atualizar_clima_agora(lambda frac: _fetch_state.update(pct=85 + int(14 * frac)))
        except Exception as exc:  # clima falhou nao estraga a busca do BioScout
            print(f"[atualizar] clima das ultimas 24h falhou: {exc}")
        with _fetch_lock:
            _fetch_state["last_error"] = error
            _fetch_state["sem_permissao"] = sem_permissao
    except Exception as exc:  # nunca deixa a thread morrer silenciosamente
        with _fetch_lock:
            _fetch_state["last_error"] = str(exc)
    finally:
        with _fetch_lock:
            _fetch_state["running"] = False
        try:
            ULTIMA_BUSCA_MARCA.touch()
        except OSError:
            pass


def _atualizar_clima_agora(progresso=None):
    """Chuva/umidade das ultimas 24h de todas as fazendas, na hora (pedido do Alan, 27/11/2026): roda no fim do
    "🔄 Atualizar" do Alertas. So' os ultimos 2 dias de cada coordenada e estacao oficial; limpa o cache em memoria."""
    with app.app_context():
        coords = _weather_coords_all()
        pontos, estacoes = set(), set()
        for site, latlon in coords.items():
            if not latlon:
                continue
            if latlon[0] == INTERPOLACAO_SENTINEL:
                for par in latlon[1:]:
                    cc, codigo = par.split(":", 1)
                    est = next((e for e in countries.get_country(cc)["station_provider"].get_estacoes()
                                if e["codigo"] == codigo), None)
                    if est:
                        pontos.add((round(float(est["lat"]), 4), round(float(est["lon"]), 4)))
            else:
                pontos.add((round(float(latlon[0]), 4), round(float(latlon[1]), 4)))
            oficial = _estacao_oficial_do_site(site)
            if oficial:
                estacoes.add(tuple(oficial))
    tarefas = [(weather_forecast.atualizar_horas_recentes, p) for p in pontos] + \
              [(weather_forecast.atualizar_estacao_recente, e) for e in estacoes]
    feitas = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for fut in concurrent.futures.as_completed([ex.submit(f, *args) for f, args in tarefas]):
            feitas += 1
            try:
                fut.result()
            except Exception:
                pass
            if progresso and tarefas:
                progresso(feitas / len(tarefas))
    weather_forecast.salvar()
    _weather_cache.clear()


def _start_fetch_if_not_running():
    """Retorna True se uma nova busca foi iniciada agora, False se ja tinha uma rodando."""
    with _fetch_lock:
        if _fetch_state["running"]:
            return False
        _fetch_state["running"] = True
        _fetch_state["last_error"] = None
        _fetch_state["pct"] = 0
    threading.Thread(target=_run_fetch_in_background, daemon=True).start()
    return True


def _data_age_seconds():
    """Tempo desde a ULTIMA BUSCA no BioScout (marca gravada no fim de
    cada busca) -- antes era a data do spore_counts.csv, que nao muda
    quando o BioScout nao traz leitura nova: ai' toda abertura de pagina
    disparava outra busca completa, sem parar (deixava a navegacao lenta)."""
    for caminho in (ULTIMA_BUSCA_MARCA, SPORE_CSV):
        try:
            return time.time() - caminho.stat().st_mtime
        except FileNotFoundError:
            continue
    return None  # nunca foi buscado ainda


def _maybe_auto_refresh():
    """Chamado ao abrir Painel/Recomendacoes: se os dados estao velhos e
    nenhuma busca esta rodando, dispara uma atualizacao sozinha em segundo
    plano (nao trava a pagina -- ela mostra os dados que tiver agora).
    Retorna True se uma busca nova foi iniciada agora. So funciona se
    `_fetch_configured()` -- ou BIOSCOUT_USERNAME/BIOSCOUT_PASSWORD (busca
    em Python, roda em qualquer lugar) ou o script PowerShell local."""
    if not _fetch_configured():
        return False
    age = _data_age_seconds()
    if age is None or age > AUTO_REFRESH_MAX_AGE_SECONDS:
        return _start_fetch_if_not_running()
    return False


def _load_translations():
    """Garante que toda doenca ja vista nos dados tenha uma linha na tabela
    de traducao (doencas novas do BioScout entram prontas para editar, com
    o nome em ingles ou o padrao conhecido, e o nome cientifico ja
    preenchido quando o BioScout mandar), junta linha duplicada de doenca
    que sobrou de antes da normalizacao de capitalizacao existir (ver
    `data_reader.nome_canonico_para`/`models.merge_duplicate_disease_translations`)
    e devolve o mapa atual."""
    _sincronizar_apelidos()  # grafia fixa + doencas fundidas antes de ler os nomes
    try:
        display_names = data_reader.read_unique_display_names()
        models.ensure_disease_translations(display_names, data_reader.DOENCA_MAP, data_reader.read_scientific_names())
        canonico_por_atual = {
            en: data_reader.nome_canonico_para(en) for en in models.get_all_disease_translations()
        }
        models.merge_duplicate_disease_translations(canonico_por_atual)
    except FileNotFoundError:
        pass
    return models.get_all_disease_translations()


DIAS_DOENCA_NOVA = 3


@app.template_global()
def doencas_sem_traducao():
    """Doencas do BioScout ainda com o nome em ingles (nova, sem traducao no
    DOENCA_MAP): aviso pro Master em Alertas e em Doenças/Culturas (11/11/2026)."""
    editadas = models.doencas_nome_editado()  # nome em ingles escolhido a mao nao e' "sem traducao"
    return sorted(en for en, d in models.get_all_disease_translations().items()
                  if not models.is_manual_disease(en) and en not in editadas and (d.get("nome_pt") or en) == en)


# Oidio e Alternaria: doencas secundarias de importancia so' nesses estados (pedido do Alan, 14/11/2026).
ESTADOS_DOENCA_SECUNDARIA = ["MS", "PR", "RS", "SC", "SP"]
_DOENCAS_SECUNDARIAS = ("oidio", "alternaria", "erysiphe", "microsphaera")


def _estados_por_doenca():
    """{doenca_en: [UF]} das doencas que so' aparecem em Alertas/Recomendações/relatorios em alguns estados.
    Escolha gravada em Doenças/Culturas vale; sem escolha, Oidio e Alternaria = ESTADOS_DOENCA_SECUNDARIA."""
    cache = getattr(g, "_estados_por_doenca", None)
    if cache is None:
        gravados = models.get_doenca_estados()
        cache = {}
        for en, info in _disease_info_cached().items():
            if en in gravados:
                ufs = gravados[en]
            else:
                texto = _chave_alfabetica(f"{en} {info.get('nome_pt') or ''} {info.get('nome_cientifico') or ''}")
                ufs = ESTADOS_DOENCA_SECUNDARIA if any(n in texto for n in _DOENCAS_SECUNDARIAS) else []
            if ufs:
                cache[en] = set(ufs)
        g._estados_por_doenca = cache
    return cache


def _uf_da_fazenda(site):
    """UF da fazenda no Brasil: a digitada (cadastro/Dados da fazenda), senao a da estacao INMET mais proxima.
    Fora do Brasil ou sem como saber = None."""
    cache = getattr(g, "_uf_da_fazenda", None)
    if cache is None:
        cache = g._uf_da_fazenda = {}
    if site in cache:
        return cache[site]
    uf = None
    # "cliente-ponto:<id>" = esporos estimados do app, que alimentam o quadro de favorabilidade: fica tudo.
    if not site.startswith("cliente-ponto:") and models.get_all_site_countries().get(site, countries.DEFAULT_COUNTRY) == "BR":
        ponto = _ponto_da_fazenda(site)
        uf = ((ponto or models.get_fazendas_dados().get(site) or {}).get("uf") or "").strip().upper() or None
        if uf not in UFS_BR:
            # "3 Irmaos - MT": estado no fim do nome (mesma regra do preenchimento automatico).
            uf = next((m.group(1).upper() for nome in (_nome_exibicao(site), site)
                       if (m := _UF_NO_NOME.search(nome or "")) and m.group(1).upper() in UFS_BR), None)
        if not uf:
            por_site = getattr(g, "_uf_por_site_cache", None)
            if por_site is None:
                try:
                    por_site = _uf_por_site()
                except Exception:
                    por_site = {}
                g._uf_por_site_cache = por_site
            uf = por_site.get(site)
    cache[site] = uf if uf in UFS_BR else None
    return cache[site]


def _filtrar_por_estado(cards_by_site):
    """Tira as doencas que nao valem no estado da fazenda (ex.: Oidio fora de SP/MS/PR/SC/RS). Nao mexe no
    quadro de favorabilidade do app. Fazenda sem estado conhecido mostra tudo."""
    restritas = _estados_por_doenca()
    if not restritas:
        return cards_by_site
    resultado = {}
    for site, cards in cards_by_site.items():
        if any(c["doenca_en"] in restritas for c in cards):
            uf = _uf_da_fazenda(site)
            if uf:
                cards = [c for c in cards if c["doenca_en"] not in restritas or uf in restritas[c["doenca_en"]]]
        resultado[site] = cards
    return resultado


def _filter_cards_by_cultura(cards_by_site, culturas_by_site, doenca_culturas, safra=None):
    """Se a fazenda tiver uma cultura atual definida numa safra (aba
    Fazendas/Recomendacoes), mostra so os cartoes de doencas marcadas para
    essa cultura na matriz da aba Doencas (`doenca_culturas`) -- doenca sem
    nenhuma marcacao na matriz ainda NUNCA e' escondida, pra nao sumir um
    alerta novo/desconhecido por engano (segue a hierarquia da aba
    Doencas). Cultura "" (vazio, ainda nao decidida) NAO mostra doenca
    nenhuma -- forca decidir "Todos" (mostra tudo, sem filtro nenhum,
    equivalente ao comportamento antigo do vazio) ou uma cultura
    especifica, de proposito, pedido explicito do usuario.

    Com `safra` definido (Recomendacoes Safra / 2a Safra), usa so a
    cultura daquela safra. Sem `safra` (envio agendado, sem uma safra
    especifica escolhida), usa a uniao das culturas de todas as safras da
    fazenda -- fazenda com Soja na Safra e Milho na 2a Safra mostra as
    doencas das duas; se qualquer uma das safras estiver em "Todos", vale
    "Todos" pra fazenda inteira nesse caso."""
    filtered = {}
    for site, cards in cards_by_site.items():
        if safra:
            valores = {culturas_by_site.get((site, safra), {}).get("cultura")}
        else:
            valores = {
                culturas_by_site.get((site, s), {}).get("cultura") for s, _ in models.SAFRAS
            }
        valores.discard(None)
        if CULTURA_TODOS in valores:
            filtered[site] = cards
            continue
        culturas_ativas = {v for v in valores if v}
        if not culturas_ativas:
            filtered[site] = []  # "(vazio)" em todas as safras consideradas -- ainda nao decidiram, nao mostra nada
            continue
        filtered[site] = [
            c for c in cards
            if not doenca_culturas.get(c["doenca_en"]) or doenca_culturas[c["doenca_en"]] & culturas_ativas
        ]
    return _filtrar_por_estado(filtered)


def _anotacoes_da_fazenda(site, culturas, translations, doenca_culturas, notes, notas_padrao):
    """Anotacao por doenca na aba Manejos (antes so' na aba Recomendacoes):
    as doencas das culturas das safras da fazenda, pela mesma regra de
    `_filter_cards_by_cultura` (doenca sem cultura marcada sempre entra;
    nenhuma cultura escolhida = nenhuma doenca). Mesma chave (fazenda,
    nome da doenca) e mesma anotacao padrao da Biblioteca."""
    culturas = {c for c in culturas if c}
    if not culturas:
        return []
    linhas = []
    for doenca_en, info in translations.items():
        if CULTURA_TODOS in culturas or not doenca_culturas.get(doenca_en) or doenca_culturas[doenca_en] & culturas:
            padrao = notas_padrao.get(doenca_en, "")
            linhas.append({
                "doenca": info["nome_pt"], "nota_padrao": padrao,
                "nota": notes.get((site, info["nome_pt"]), "") or padrao,
            })
    return sorted(linhas, key=lambda l: _chave_alfabetica(l["doenca"]))


def _cultura_label(site, safra, culturas_by_site):
    """Nome da cultura atual pra mostrar no relatorio (WhatsApp/"Copiar
    recomendacao"). Com `safra` definida, usa so a cultura daquela safra;
    sem `safra` (envio agendado, uniao das safras), junta os nomes
    diferentes com " / " (ex.: "Soja / Milho"). "" se estiver "(vazio)"
    em todas as safras consideradas."""
    if safra:
        return culturas_by_site.get((site, safra), {}).get("cultura") or ""
    nomes = []
    for s, _ in models.SAFRAS:
        c = culturas_by_site.get((site, s), {}).get("cultura")
        if c and c not in nomes:
            nomes.append(c)
    return " / ".join(nomes)


def _fungicida_ordem_all_cached():
    """Cache por requisicao (flask.g, ver `_nome_exibicao` pro mesmo
    padrao) de `models.get_all_fungicida_ordem()` -- montar a
    recomendacao de VARIAS fazendas na mesma requisicao (aba
    Recomendacoes) chamava `models.get_fungicida_ordem` uma vez por
    doenca/tipo/fazenda (bug de performance real: 32 conexoes SQLite so'
    pra isso numa unica carga da pagina, com so' 11 fazendas). Reseta
    sozinho a cada requisicao nova (`g` e' por-requisicao)."""
    val = getattr(g, "_fungicida_ordem_all", None)
    if val is None:
        val = models.get_all_fungicida_ordem()
        g._fungicida_ordem_all = val
    return val


def _ordem_fungicida(doenca, tipo, n):
    """Mesmo resultado de `models.get_fungicida_ordem(doenca, tipo, n)`,
    so' que a partir do cache por-requisicao acima (sem abrir conexao
    nova) -- ver `_apply_fungicida_overrides`."""
    order = [i for i in _fungicida_ordem_all_cached().get((doenca, tipo), []) if i < n]
    faltando = [i for i in range(n) if i not in order]
    return order + faltando


def _fungicida_proibido(tipo, ingrediente):
    """Produto que nunca aparece (Biblioteca, Recomendacoes, texto, PDF,
    relatorios): quimico banido/sem registro vigente no Agrofit, ou
    "biologico" que nao e' microrganismo (oleo mineral, neem...)."""
    if not ingrediente:
        return False
    if tipo == "quimico":
        return agrofit_dados.produto_sem_registro(ingrediente)
    return not agrofit_dados.eh_biologico(ingrediente)


def _apply_fungicida_overrides(doenca, tipo, itens, overrides, cultura=None, bloqueios=None):
    """Aplica edicoes feitas pelo admin (tela Fungicidas) sobre a lista
    padrao de ingredientes ativos daquela doenca -- itens sem edicao saem
    exatamente como em fungicida_data.py -- e depois reordena conforme os
    botoes "mover pra cima/baixo" (models.get_fungicida_ordem), para que o
    admin possa colocar os melhores tratamentos da regiao no topo (so os 3
    primeiros aparecem nas abas Recomendacoes). `cultura`/`bloqueios`
    (so' para tipo="quimico"): um item marcado como sem registro pra
    aquela cultura (models.get_all_fungicida_registro_bloqueado) e' tratado
    como removido nessa fazenda -- sem marcacao nenhuma, continua
    aparecendo normalmente (nunca esconde por omissao, so' quando alguem
    desmarca explicitamente). Consideram tambem as linhas extras em branco
    da aba Fungicidas (`fungicida_data.n_linhas`: 10 quimicos, 4
    biologicos), entao um produto cadastrado numa dessas linhas extras aparece aqui
    normalmente; linhas deixadas vazias sao ignoradas."""
    bloqueios = bloqueios or {}
    n_real = len(itens)
    n = fungicida_data.n_linhas(tipo, n_real)
    if n == 0:
        return []
    content = []
    for idx in range(n):
        item = itens[idx] if idx < n_real else {"ingrediente": "", "classe": None}
        override = overrides.get((doenca, tipo, idx))
        culturas_bloqueadas = bloqueios.get((doenca, tipo, idx))
        if override and override["removido"]:
            content.append(None)  # historico de remocoes antigas, se houver
        elif cultura and culturas_bloqueadas and cultura in culturas_bloqueadas:
            content.append(None)  # sem registro pra essa cultura -- nao recomenda
        elif override:
            content.append(None if _fungicida_proibido(tipo, override["ingrediente"])
                           else {"ingrediente": override["ingrediente"], "classe": override["classe"]})
        elif not item["ingrediente"] or _fungicida_proibido(tipo, item["ingrediente"]):
            content.append(None)  # linha vazia ou produto proibido -- nao aparece na recomendacao
        else:
            content.append(item)
    order = _ordem_fungicida(doenca, tipo, n)
    return [content[i] for i in order if content[i] is not None]


def _build_recomendacao_grupo(doenca, tipo, grupo, overrides, cultura=None, bloqueios=None):
    """Monta {fonte, fonte_url, itens} de um grupo (quimico/biologico) de uma
    doenca, ja com as edicoes/remocoes do admin (e o filtro de registro por
    cultura, so' pra quimicos) aplicados."""
    if not grupo:
        return None
    itens = _apply_fungicida_overrides(doenca, tipo, grupo["itens"], overrides, cultura=cultura, bloqueios=bloqueios)
    return {"fonte": grupo["fonte"], "fonte_url": grupo["fonte_url"], "itens": itens}


def _fmt_num(n):
    return f"{n:g}"


def _formatar_condicoes_germinacao(info):
    """Monta o texto exibido na aba Manejo (e na propria aba Doencas) a
    partir dos limites numericos cadastrados (germ_temp_min/max, germ_ur_min,
    germ_molhamento_horas, germ_agua_livre_inibe) -- coluna unica que serve
    tanto de texto legivel quanto de base de calculo da luz de risco (ver
    `_calc_risco_germinacao`), pra nunca ficar um dessincronizado do outro."""
    temp_min, temp_max = info.get("germ_temp_min"), info.get("germ_temp_max")
    if temp_min is None or temp_max is None:
        return ""
    partes = [f"{_fmt_num(temp_min)}-{_fmt_num(temp_max)}°C"]
    ur_min = info.get("germ_ur_min")
    if ur_min is not None:
        partes.append(f"UR≥{_fmt_num(ur_min)}%")
    if info.get("germ_agua_livre_inibe"):
        partes.append("chuva/agua livre atrapalha a germinacao")
    else:
        molhamento = info.get("germ_molhamento_horas")
        if molhamento:
            partes.append(f"molhamento foliar {_fmt_num(molhamento)}h+")
    return ", ".join(partes)


def _fungicida_overrides_cached():
    """Cache por requisicao (ver `_fungicida_ordem_all_cached`) de
    `models.get_all_fungicida_overrides()`."""
    val = getattr(g, "_fungicida_overrides", None)
    if val is None:
        val = models.get_all_fungicida_overrides()
        g._fungicida_overrides = val
    return val


def _fungicida_bloqueios_cached():
    """Cache por requisicao (ver `_fungicida_ordem_all_cached`) de
    `models.get_all_fungicida_registro_bloqueado()`."""
    val = getattr(g, "_fungicida_bloqueios", None)
    if val is None:
        val = models.get_all_fungicida_registro_bloqueado()
        g._fungicida_bloqueios = val
    return val


def _fungicida_notas_cached():
    """Cache por requisicao de `models.get_all_fungicida_notas()`."""
    val = getattr(g, "_fungicida_notas", None)
    if val is None:
        val = models.get_all_fungicida_notas()
        g._fungicida_notas = val
    return val


def _disease_info_cached():
    """Cache por requisicao (ver `_fungicida_ordem_all_cached`) de
    `models.get_all_disease_info()`."""
    val = getattr(g, "_disease_info", None)
    if val is None:
        val = models.get_all_disease_info()
        g._disease_info = val
    return val


def _build_site_diseases(site, cards, notes, fungicida_overrides=None, cultura=None):
    """A partir dos cartoes (todas as doencas) de uma fazenda, monta a lista
    das que estao em Atencao/Perigo com a recomendacao de fungicida (quando
    houver) e a anotacao manual salva -- usado pela tela de Recomendacoes,
    pelo envio manual de WhatsApp e pelo envio agendado. `cultura` (cultura
    atual da fazenda/safra) filtra os quimicos sem registro pra ela -- ver
    `_apply_fungicida_overrides`. Chamado uma vez POR FAZENDA na aba
    Recomendacoes (varias fazendas na mesma requisicao) -- os "get_all"
    abaixo usam cache por-requisicao (`g`, mesmo padrao de
    `_nome_exibicao`) pra nao reabrir conexao a cada fazenda (bug de
    performance real: era a maior fatia do tempo dessa pagina)."""
    if fungicida_overrides is None:
        fungicida_overrides = _fungicida_overrides_cached()
    bloqueios = _fungicida_bloqueios_cached()
    disease_info = _disease_info_cached()
    notas_padrao = _fungicida_notas_cached()
    diseases = []
    for card in cards:
        if card["status"] not in ("Perigo", "Atencao"):
            continue
        doenca_en = card["doenca_en"]
        rec = fungicida_data.get_recomendacao(doenca_en)
        quimicos = _build_recomendacao_grupo(
            doenca_en, "quimico", rec["quimicos"], fungicida_overrides, cultura=cultura, bloqueios=bloqueios,
        ) if rec else None
        biologicos = _build_recomendacao_grupo(doenca_en, "biologico", rec["biologicos"], fungicida_overrides) if rec else None
        info = disease_info.get(doenca_en, {})
        diseases.append({
            "doenca": card["doenca"],
            "doenca_en": doenca_en,
            "status": card["status"],
            "concentracao": card["concentracao"],
            "data": card["data"],
            "rotulo": card["doenca"],
            "cientifico": info.get("nome_cientifico", ""),
            "germinacao": _formatar_condicoes_germinacao(info),
            "germ_temp_min": info.get("germ_temp_min"),
            "germ_temp_max": info.get("germ_temp_max"),
            "germ_ur_min": info.get("germ_ur_min"),
            "germ_agua_livre_inibe": info.get("germ_agua_livre_inibe", False),
            "germ_molhamento_horas": info.get("germ_molhamento_horas"),
            "quimicos": quimicos,
            "biologicos": biologicos,
            "classe_label": fungicida_data.CLASSE_LABEL,
            # Sem anotacao propria da fazenda, vale a anotacao padrao da
            # doenca na Biblioteca de fungicidas.
            "nota": notes.get((site, card["doenca"]), "") or notas_padrao.get(doenca_en, ""),
            "nota_padrao": notas_padrao.get(doenca_en, ""),
        })
    diseases.sort(key=lambda d: (0 if d["status"] == "Perigo" else 1, d["doenca"]))
    return diseases


def _build_riscos_climaticos_sem_leitura(cards):
    """Uma linha por doenca ja monitorada nessa fazenda (a partir de
    TODOS os cards, sem exigir status Atencao/Perigo -- ao contrario de
    `_build_site_diseases`), com nome cientifico + condicoes de
    germinacao, mas SEM status/concentracao/recomendacao de fungicida.
    Usado quando a estacao esta ha muito tempo sem leitura nova
    (`bloqueado`, ver `_nivel_dados_defasados`) -- nesse caso nao da'
    mais pra confiar no ultimo status conhecido (pode estar bem
    desatualizado), mas o RISCO CLIMATICO (`_calc_risco_germinacao`,
    100% baseado no clima da Open-Meteo, nunca depende do sensor
    BioScout) continua valido e pode avisar a fazenda de uma condicao
    favoravel a' germinacao mesmo sem confirmar a presenca do fungo --
    pedido explicito do usuario. NAO inclui recomendacao de
    fungicida/observacao (isso pressupoe deteccao confirmada, que aqui
    nao existe) -- so' o alerta climatico. O chamador ainda precisa
    calcular `risco`/`previsao_risco` (mesma `_calc_risco_germinacao`/
    `_calc_previsao_risco_germinacao` usada pra `diseases`) e filtrar
    pra quem esta em risco medio/alto, senao a lista sai cheia de
    doenca com risco baixo (nao acionavel)."""
    disease_info = _disease_info_cached()
    vistos = {}
    for card in cards:
        doenca_en = card["doenca_en"]
        if doenca_en in vistos:
            continue
        info = disease_info.get(doenca_en, {})
        if info.get("germ_temp_min") is None or info.get("germ_temp_max") is None:
            continue  # sem germinacao cadastrada -- risco climatico nunca calcula, nao vale colocar na lista
        vistos[doenca_en] = {
            "doenca": card["doenca"], "doenca_en": doenca_en, "rotulo": card["doenca"],
            "cientifico": info.get("nome_cientifico", ""),
            "germinacao": _formatar_condicoes_germinacao(info),
            "germ_temp_min": info.get("germ_temp_min"), "germ_temp_max": info.get("germ_temp_max"),
            "germ_ur_min": info.get("germ_ur_min"), "germ_agua_livre_inibe": info.get("germ_agua_livre_inibe", False),
            "germ_molhamento_horas": info.get("germ_molhamento_horas"),
        }
    return list(vistos.values())


_MOLHAMENTO_PADRAO_HORAS = 6  # usado quando a doenca nao tem um numero de horas proprio cadastrado


def _calc_risco_germinacao(disease, weather):
    """Luz de risco de germinacao do esporo (verde/amarelo/vermelho) pra
    aba Manejo, WhatsApp e PDF -- calibrado com o horario OBSERVADO das
    ultimas 24h (Open-Meteo `past_days=1`, ver `weather_forecast.py`), nao
    so' a leitura do instante: conta quantas dessas 24h tiveram
    temperatura E umidade/chuva favoraveis AO MESMO TEMPO pra germinacao
    dessa doenca, e compara com o numero de horas de molhamento foliar
    minimo cadastrado na aba Doencas (ou 6h, se a doenca nao tiver um
    numero proprio). E' um indicador rapido baseado no clima de superficie
    (a rede nao tem sensor de molhamento foliar de verdade) -- nao
    substitui avaliacao agronomica. Retorna None quando falta clima ou
    limite cadastrado (esconde a luz).

    Regra: horas favoraveis >= limiar de molhamento -> vermelho (alto,
    ja' acumulou o tempo minimo pro fungo germinar); >= metade do limiar
    -> amarelo (medio, caminho pra' completar); menos que isso -> verde
    (baixo). Pra fungos onde agua livre atrapalha em vez de ajudar (ex.
    oidio), uma hora com chuva CONTA CONTRA a hora favoravel, nao a favor."""
    temp_min, temp_max, ur_min = disease.get("germ_temp_min"), disease.get("germ_temp_max"), disease.get("germ_ur_min")
    if temp_min is None or temp_max is None or not weather:
        return None
    agua_livre_inibe = disease.get("germ_agua_livre_inibe")

    horas = weather.get("ultimas_24h")
    if horas:
        favoraveis = 0
        for h in horas:
            temp, umidade, chuva = h.get("temp"), h.get("umidade"), h.get("chuva") or 0
            if temp is None:
                continue
            temp_ok = temp_min <= temp <= temp_max
            umidade_ok = False
            if ur_min is not None and umidade is not None:
                if agua_livre_inibe:
                    umidade_ok = umidade >= ur_min and chuva <= 0.2
                else:
                    umidade_ok = umidade >= ur_min or chuva > 0.2
            if temp_ok and umidade_ok:
                favoraveis += 1
        limiar = disease.get("germ_molhamento_horas") or _MOLHAMENTO_PADRAO_HORAS
        if favoraveis >= limiar:
            return "vermelho"
        if favoraveis >= limiar / 2:
            return "amarelo"
        return "verde"

    # sem horario (weather antigo em cache, ou falha parcial da API) --
    # cai pra' comparacao simples com a leitura do instante.
    temp = weather.get("temperatura_atual")
    if temp is None:
        return None
    umidade = weather.get("umidade_atual")
    chuva = weather.get("chuva_atual_mm") or 0
    temp_ok = temp_min <= temp <= temp_max
    umidade_ok = False
    if ur_min is not None and umidade is not None:
        if agua_livre_inibe:
            umidade_ok = umidade >= ur_min and chuva <= 0.2
        else:
            umidade_ok = umidade >= ur_min or chuva > 0.2
    if temp_ok and umidade_ok:
        return "amarelo"
    return "verde"


def calc_risco_diario_pct(disease, horas_do_dia):
    """Mesma regra de `_calc_risco_germinacao` (temp E umidade/chuva
    favoraveis ao mesmo tempo, ver comentario la' pra detalhe de
    `agua_livre_inibe`), mas aplicada num dia HISTORICO (clima horario de
    fonte externa, ver `_completar_clima_horario`) em vez do forecast ao
    vivo, e devolvendo um percentual 0-100 (horas favoraveis / horas de
    molhamento minimo da doenca, capado em 100%) em vez da luz
    verde/amarelo/vermelho -- usado no grafico de risco de infeccao da
    aba Graficos. Retorna None quando falta clima ou limite cadastrado."""
    temp_min, temp_max, ur_min = disease.get("germ_temp_min"), disease.get("germ_temp_max"), disease.get("germ_ur_min")
    if temp_min is None or temp_max is None or not horas_do_dia:
        return None
    agua_livre_inibe = disease.get("germ_agua_livre_inibe")
    favoraveis = 0
    for h in horas_do_dia:
        temp, umidade, chuva = h.get("temp"), h.get("umidade"), h.get("chuva") or 0
        if temp is None:
            continue
        temp_ok = temp_min <= temp <= temp_max
        umidade_ok = False
        if ur_min is not None and umidade is not None:
            if agua_livre_inibe:
                umidade_ok = umidade >= ur_min and chuva <= 0.2
            else:
                umidade_ok = umidade >= ur_min or chuva > 0.2
        if temp_ok and umidade_ok:
            favoraveis += 1
    limiar = disease.get("germ_molhamento_horas") or _MOLHAMENTO_PADRAO_HORAS
    return round(min(100, favoraveis / limiar * 100))


_RISCO_LABELS = {"vermelho": "Alto", "amarelo": "Médio", "verde": "Baixo"}
_RISCO_EMOJI = {"vermelho": "🔴", "amarelo": "🟡", "verde": "🟢"}


def _risco_label(risco):
    """'vermelho'/'amarelo'/'verde' -> 'Alto'/'Médio'/'Baixo' (Manejo,
    WhatsApp e PDF usam o mesmo rotulo pro Risco climático)."""
    return _RISCO_LABELS.get(risco)


# Nivel de acao por doenca (regra do Alan, 15/11/2026): concentracao de esporos (Perigo = alta, Atencao = media,
# o resto = baixa) x dias de risco ALTO de infeccao nos proximos 5.
DIAS_RISCO_ALTO_PARA_ACAO = 3
NIVEIS_ACAO = {
    "preparar": {"ordem": 0, "emoji": "🔴", "rotulo": "Preparar aplicação",
                 "texto": "Acompanhar o estádio fenológico e, se estiver no momento, preparar a aplicação."},
    "acompanhar": {"ordem": 1, "emoji": "🟡", "rotulo": "Acompanhar",
                   "texto": "Acompanhar o estádio fenológico e os sinais de infecção."},
    "monitorar": {"ordem": 2, "emoji": "🟢", "rotulo": "Monitorar", "texto": "Monitorar."},
}


# "(-)" = fungos do quadro de favorabilidade sem leitura de esporos (pedido do Alan, 15/11/2026): o monitorado pela
# estacao sem leitura recente comeca igual a Media; o nao monitorado (*) igual a Baixa.
CONCENTRACOES_ACAO = [("Perigo", "Alta"), ("Atencao", "Média"), ("Normal", "Baixa"),
                      ("SemLeitura", "(-) Sem leitura"), ("NaoMonitorada", "(-) Não monitorada *")]
_MATRIZ_ACAO_PADRAO = {"Perigo": ["preparar", "acompanhar"], "Atencao": ["acompanhar", "monitorar"],
                       "Normal": ["monitorar", "monitorar"], "SemLeitura": ["acompanhar", "monitorar"],
                       "NaoMonitorada": ["monitorar", "monitorar"]}


def _regras_nivel_acao():
    """Regras editaveis em Doenças/Culturas > "Nível de ação" (pedido do Alan, 15/11/2026; setting
    `regras_nivel_acao`): dias de risco alto, nivel de cada concentracao (com/sem os dias) e texto de cada nivel."""
    cache = None
    try:
        cache = getattr(g, "_regras_nivel_acao", None)
    except RuntimeError:
        pass
    if cache is not None:
        return cache
    try:
        gravado = json.loads(models.get_setting("regras_nivel_acao") or "{}")
    except (TypeError, ValueError):
        gravado = {}
    dias = gravado.get("dias")
    regras = {
        "dias": dias if isinstance(dias, int) and 1 <= dias <= 5 else DIAS_RISCO_ALTO_PARA_ACAO,
        "matriz": {c: [v if v in NIVEIS_ACAO else p for v, p in zip((gravado.get("matriz") or {}).get(c) or padrao, padrao)]
                   for c, padrao in _MATRIZ_ACAO_PADRAO.items()},
        "niveis": {k: {**v, **{campo: ((gravado.get("niveis") or {}).get(k) or {}).get(campo) or v[campo]
                               for campo in ("rotulo", "texto")}} for k, v in NIVEIS_ACAO.items()},
    }
    try:
        g._regras_nivel_acao = regras
    except RuntimeError:
        pass
    return regras


def _nivel_acao(status, previsao_risco):
    """Concentracao (Perigo = alta, Atencao = media, resto = baixa) x dias de risco ALTO nos 5 da previsao, pelas
    regras de Doenças/Culturas (padrao do Alan: alta + 3 dias = preparar; alta com menos ou media + 3 = acompanhar;
    o resto = monitorar)."""
    regras = _regras_nivel_acao()
    altos = sum(1 for p in (previsao_risco or [])[:5] if p.get("risco") == "vermelho")
    linha = regras["matriz"].get(status if status in regras["matriz"] else "Normal")
    chave = linha[0] if altos >= regras["dias"] else linha[1]
    return {"chave": chave, "dias_alto": altos, **regras["niveis"][chave]}


def _com_nivel_acao(diseases):
    """Marca `acao` em cada doenca (depois do `previsao_risco`) e poe as mais urgentes primeiro."""
    for d in diseases:
        d["acao"] = _nivel_acao(d.get("status"), d.get("previsao_risco"))
    diseases.sort(key=lambda d: (d["acao"]["ordem"], 0 if d.get("status") == "Perigo" else 1, d.get("doenca") or ""))
    return diseases


def _calc_previsao_risco_germinacao(disease, weather):
    """Extensao do Risco de Infeccao (`_calc_risco_germinacao`) pros
    proximos 5 dias, pro WhatsApp e o PDF -- mesma conta do grafico de
    Risco de Infeccao da aba Graficos (`calc_risco_diario_pct`, que usa a
    previsao horaria da Open-Meteo em `previsao_horaria_por_dia`, ja
    incluida em `weather` por `_get_weather_for_site`), so' que o
    percentual e' convertido pro rotulo Baixo/Médio/Alto (mesmas faixas:
    100%+ = Alto, 50%+ = Medio, resto = Baixo) em vez do numero bruto --
    sem percentual nenhum aparecendo pro produtor. Os dias vem de
    `weather["previsao_5_dias"]` (NAO recalculados a partir de
    `_hoje_cuiaba()`) pra' bater exatamente com os mesmos dias da linha
    de previsao de chuva -- `_hoje_cuiaba()` assume um deslocamento fixo
    (UTC-4) igual pra toda fazenda, enquanto a Open-Meteo calcula o "hoje"
    de cada `previsao_5_dias` pelo fuso horario real da coordenada
    (`timezone: "auto"`); fazenda fora do fuso de Cuiaba divergia 1 dia
    entre as duas linhas. Retorna [] quando falta previsao ou limite
    cadastrado -- nesse caso quem chama cai de volta pro Risco de
    Infeccao "de agora" (`_calc_risco_germinacao`, baseado no horario ja
    observado)."""
    if not weather:
        return []
    previsao_dias = weather.get("previsao_5_dias") or []
    previsao_horas = weather.get("previsao_horaria_por_dia") or {}
    if not previsao_dias or not previsao_horas:
        return []
    resultado = []
    for dia in previsao_dias:
        data_iso = dia.get("data")
        horas = previsao_horas.get(data_iso)
        if not horas:
            continue
        pct = calc_risco_diario_pct(disease, horas)
        if pct is None:
            continue
        if pct >= 100:
            risco = "vermelho"
        elif pct >= 50:
            risco = "amarelo"
        else:
            risco = "verde"
        resultado.append({"data_fmt": f"{data_iso[8:10]}/{data_iso[5:7]}", "risco": risco})
    return resultado


def _doencas_manuais_do_site(site, safra=None):
    """Doencas cadastradas a mao na aba Doencas (sem leitura do BioScout)
    que valem pra essa fazenda, no formato minimo de card
    ({"doenca_en", "doenca"}) que `_build_riscos_climaticos_sem_leitura`
    usa -- mesmas regras de cultura (`_filter_cards_by_cultura`) e de pais
    (doenca sem pais marcado vale pra todos) das doencas do BioScout."""
    info = _disease_info_cached()
    cards = [{"doenca_en": en, "doenca": d["nome_pt"]} for en, d in info.items() if models.is_manual_disease(en)]
    if not cards:
        return []
    cache = getattr(g, "_doencas_manuais_ctx", None)
    if cache is None:
        cache = g._doencas_manuais_ctx = (
            models.get_all_farm_culturas(), models.get_doenca_culturas(),
            models.get_all_site_countries(), models.get_doenca_paises(),
        )
    culturas_by_site, doenca_culturas, site_countries, doenca_paises = cache
    cards = _filter_cards_by_cultura({site: cards}, culturas_by_site, doenca_culturas, safra=safra)[site]
    pais = countries.get_country(site_countries.get(site, countries.DEFAULT_COUNTRY))["nome"]
    return [c for c in cards if not doenca_paises.get(c["doenca_en"]) or pais in doenca_paises[c["doenca_en"]]]


def _acao_favorabilidade(riscos, sem_leitura=False):
    """Nivel de acao das linhas do quadro de favorabilidade: doenca manual = "(-) Não monitorada", estacao sem
    leitura recente = "(-) Sem leitura", com leitura (concentracao baixa) = Baixa."""
    for d in riscos or []:
        status = "NaoMonitorada" if d["doenca_en"].startswith("manual:") else ("SemLeitura" if sem_leitura else "Normal")
        d["acao"] = _nivel_acao(status, d.get("previsao_risco"))
    return riscos


def _com_doencas_manuais(site, safra, weather, riscos):
    """`riscos` (quadro "Risco de infeccao pelo clima") com TODAS as
    doencas cadastradas a mao que valem pra fazenda, inclusive risco
    baixo -- tela de Recomendacoes e PDF (pedido do usuario, 16/10/2026);
    o texto do WhatsApp continua so' com risco medio/alto. Doenca manual
    sem germinacao cadastrada fica de fora (nao da' pra calcular)."""
    manuais = _build_riscos_climaticos_sem_leitura(_doencas_manuais_do_site(site, safra))
    for d in manuais:
        d["risco"] = _calc_risco_germinacao(d, weather)
        d["previsao_risco"] = _calc_previsao_risco_germinacao(d, weather)
    _acao_favorabilidade(manuais)
    return [d for d in (riscos or []) if not models.is_manual_disease(d["doenca_en"])] + manuais


def _riscos_climaticos_relevantes(cards, weather, site=None, safra=None, sem_leitura=False):
    """`_build_riscos_climaticos_sem_leitura` ja' com `risco`/`previsao_risco`
    calculados (mesma `_calc_risco_germinacao`/`_calc_previsao_risco_germinacao`
    de `diseases`), filtrado pra quem esta em risco medio/alto agora OU
    em algum dia da previsao dos proximos 5 dias -- risco baixo o tempo
    todo nao e' acionavel, so' vira ruido no relatorio."""
    if site:
        cards = _filtrar_por_estado({site: list(cards)})[site] + _doencas_manuais_do_site(site, safra)
    riscos = _build_riscos_climaticos_sem_leitura(cards)
    for d in riscos:
        d["risco"] = _calc_risco_germinacao(d, weather)
        d["previsao_risco"] = _calc_previsao_risco_germinacao(d, weather)
    _acao_favorabilidade(riscos, sem_leitura)
    return [
        d for d in riscos
        if d["risco"] in ("amarelo", "vermelho")
        or any(p["risco"] in ("amarelo", "vermelho") for p in (d.get("previsao_risco") or []))
    ]


def _riscos_climaticos_sem_alerta(cards, weather, diseases, site=None, safra=None):
    """Doencas da fazenda com risco de infeccao MEDIO/ALTO (agora ou em
    algum dos proximos 5 dias) que NAO estao em alerta de esporos
    (`diseases`, Atencao/Perigo) -- pedido do usuario (15/10/2026): toda
    doenca com risco alto/moderado tem que aparecer com o risco por dia,
    nao so' as com concentracao alta de esporos. Mesma conta e filtro de
    `_riscos_climaticos_relevantes`."""
    em_alerta = {d["doenca_en"] for d in diseases}
    return [d for d in _riscos_climaticos_relevantes(cards, weather, site, safra) if d["doenca_en"] not in em_alerta]


def _fmt_ingrediente(item, classe_label):
    if item.get("classe"):
        return f"{item['ingrediente']} ({classe_label.get(item['classe'], item['classe'])})"
    return item["ingrediente"]


_WHATSAPP_SEPARADOR = "━" * 15


def _nome_exibicao(site):
    """Nome "bonito" da fazenda pra mostrar em qualquer tela/relatorio --
    fonte UNICA usada em todo o site (Painel, Mapa, Manejo, WhatsApp, PDF,
    Graficos), pra uma troca na aba Fazendas refletir em todo lugar de
    uma vez so'. NUNCA usar pra casar com o CSV do BioScout/tabelas do
    banco -- so' pra EXIBICAO; o `site_name` real continua sendo a chave
    em todo lugar. Fazenda virtual/estimada usa o nome cadastrado direto
    no banco (`nome` em `virtual_farms`, editavel desde sempre em Mapa
    Interpolado) -- o padrao de site_name difere por tipo ('"{nome}" -
    OneAgro' pra doenca, '{nome} - Clima - OneAgro' pra clima, ver
    `models._virtual_farm_site_name`), entao so' esse lookup direto
    funciona pros dois sem quebrar. Fazenda real (site_name imutavel, e' a
    chave de casamento com o CSV do BioScout) usa a escolha manual da aba
    Fazendas (`site_display_names`) quando existir, senao cai no nome
    derivado do proprio site_name (tira o prefixo 'OneAgro - ', mesmo
    padrao de sempre). Chamada em loop sobre varias fazendas em quase
    toda tela -- em vez de reler as 2 tabelas inteiras do banco a cada
    fazenda, cacheia as duas em `flask.g` (reiniciado a cada
    requisicao, nunca serve dado de uma requisicao anterior) na
    primeira chamada dessa requisicao."""
    virtual_farms_by_site = getattr(g, "_virtual_farms_by_site", None)
    if virtual_farms_by_site is None:
        virtual_farms_by_site = {vf["site_name"]: vf for vf in models.get_all_virtual_farms()}
        g._virtual_farms_by_site = virtual_farms_by_site
    vf = virtual_farms_by_site.get(site)
    if vf:
        return vf["nome"]
    site_display_names = getattr(g, "_site_display_names", None)
    if site_display_names is None:
        site_display_names = models.get_all_site_display_names()
        g._site_display_names = site_display_names
    override = site_display_names.get(site)
    if override:
        return override
    return site.split(" - ", 1)[1] if " - " in site else site


_SEP_RELATORIO = "━" * 20


def _cabecalho_relatorio_cliente():
    """Linhas do topo do relatorio de texto (WhatsApp e aba Relatorios do app) que vem logo abaixo do nome da
    fazenda (padrao do Alan, 16/11/2026)."""
    hoje = weather_forecast._agora_cuiaba().strftime("%d/%m/%Y")
    return ["RELATÓRIO DE MONITORAMENTO E MANEJO", f"ONEAGRO - {hoje}"]


# Rodape do texto (padrao do Alan, 16/11/2026); o PDF continua com `CONTATO_RELATORIO` numa linha.
_RODAPE_TEXTO = ["", export_pdf.AVISO_AGRONOMO, "Quer ter essa ferramenta para sua lavoura, entre em contato com:",
                 "*OneAgro: (43)99114-7595*"]


def _whatsapp_titulo(site):
    """Nome da fazenda em maiusculas ('OneAgro - Grupo PIVA' -> 'GRUPO PIVA');
    fazenda de cliente com grupo economico mantem o grupo como foi digitado
    ('Grupo Mauro - FAZ PESCOCINHO')."""
    nome = _nome_exibicao(site).upper()
    dono = models.dono_da_fazenda_cliente(site)
    grupo = ((models.get_cadastro_do_usuario(dono) or {}).get("grupo_economico") or "").strip() if dono else ""
    if grupo and nome.startswith(grupo.upper() + " - "):
        nome = f"{grupo} - {nome[len(grupo) + 3:]}"
    return nome


# Rodape do relatorio (texto e PDF; pedido do Alan, 08/11/2026).
AVISO_AGRONOMO = export_pdf.AVISO_AGRONOMO
CONTATO_RELATORIO = export_pdf.CONTATO_RELATORIO


_QUANTIDADE_ESPOROS = {"Perigo": "🔴 Alta", "Atencao": "🟡 Média", "Normal": "🟢 Baixa"}


def _prob_chuva(dia):
    """" (80%)" -- probabilidade de chuva do dia (pedido do Alan, 13/11/2026); "" sem dado."""
    prob = dia.get("chuva_prob")
    return f" ({prob:.0f}%)" if isinstance(prob, (int, float)) else ""


def _linhas_previsao_chuva(previsao):
    """Previsao de chuva 1 dia por linha: "09/11: 12.2 mm (80%)" (pedido do Alan, 13/11/2026 --
    com a probabilidade, a linha de 2 dias quebrava no meio no WhatsApp)."""
    return [f"{d['data'][8:10]}/{d['data'][5:7]}: {_num_br(d['chuva_mm'])} mm" + _prob_chuva(d) for d in previsao]


def _num_br(valor):
    """1 casa com virgula ("23,6") no texto do relatorio (pedido do Alan, 16/11/2026)."""
    return f"{valor:.1f}".replace(".", ",") if isinstance(valor, (int, float)) else valor


def _format_whatsapp_message(
    site, diseases, weather=None, produtos=None, is_virtual=False, cultura=None,
    safra_label=None, plantio_linhas=None, aplicacoes_linhas=None, leitura_bioscout=None,
    mostrar_secao_doencas=True, anotacao=None, riscos_climaticos=None,
    vento_dia=None, ponto_clima=False,
):
    """Relatorio da fazenda numa mensagem de texto (WhatsApp e aba Relatorios do app), no padrao do Alan
    (16/11/2026): *FAZENDA* / RELATÓRIO DE MONITORAMENTO E MANEJO / ONEAGRO - data / Cultura -> CLIMA NA FAZENDA
    (+ previsao de chuva com probabilidade) -> DOENÇAS EM ATENÇÃO / PERIGO (esporos e risco de cada uma) ->
    RECOMENDAÇÕES: 1. ENTRAR COM APLICAÇÃO (referencias + Sugestão OneAgro), 2. ACOMPANHAR (so' o nome) ->
    "Antes de aplicar" -> rodape (`_RODAPE_TEXTO`). Sem doenca: clima + aviso (`mostrar_secao_doencas=False`
    tira o aviso; `ponto_clima=True` tira o rodape). Os demais parametros sao aceitos e ignorados."""

    def _linhas_clima():
        """Clima agora + previsao de chuva (sem min/max, igual a tela/PDF)
        -- tambem usado no caminho curto (sem doenca em Atencao/Perigo,
        sempre o caso dos pontos "so clima" da aba Alertas Clima)."""
        linhas = []
        # Mesmo conteudo pra todo cliente (pedido do Alan, 14/11/2026 -- o texto enxuto do Free saiu).
        if weather:
            partes = []
            if weather.get("temperatura_atual") is not None:
                partes.append(f"🌡️ {_num_br(weather['temperatura_atual'])} °C")
            if weather.get("umidade_atual") is not None:
                partes.append(f"💧 {weather['umidade_atual']:.0f}%" if isinstance(weather["umidade_atual"], (int, float))
                              else f"💧 {weather['umidade_atual']}%")
            if weather.get("chuva_hoje_mm") is not None:
                partes.append(f"🌧️ {_num_br(weather['chuva_hoje_mm'])} mm hoje (prev.)"
                              + _prob_chuva({"chuva_prob": weather.get("chuva_hoje_prob")}))
            linhas.append("🌦️ CLIMA NA FAZENDA")
            if partes:
                linhas.append(" · ".join(partes))
            if weather.get("previsao_5_dias"):
                linhas.append("Previsão de chuva:")
                linhas.extend(_linhas_previsao_chuva(weather["previsao_5_dias"]))
        # "Última leitura BioScout" saiu do texto (pedido do Alan, 10/11/2026).
        if anotacao:
            linhas.append("")
            linhas.append(f"📝 *Anotação:* {anotacao}")
        return linhas

    # Modelo "Monitoramento e Manejo" (pedido do Alan, 16/11/2026, igual ao PDF): resumo da semana, clima, 1. Entrar
    # com aplicação, 2. Acompanhar, produtos de folha por aplicação. Doenca em Monitorar nao entra no texto (fica no
    # quadro de favorabilidade do PDF/tela); vento, sequencia e janela de aplicacao tambem so' no PDF.
    # Padrao do Alan (16/11/2026): nome da fazenda, topo, cultura, clima, DOENÇAS EM ATENÇÃO / PERIGO (esporos e
    # risco de cada uma), RECOMENDAÇÕES (1. Entrar com aplicação: referencias + Sugestão OneAgro; 2. Acompanhar: so'
    # o nome) e rodape.
    cabecalho = [f"*{_whatsapp_titulo(site)}*"] + _cabecalho_relatorio_cliente()
    if cultura:
        cabecalho.append(f"Cultura: *{cultura.upper()}*")
    cabecalho.append(_SEP_RELATORIO)

    por_acao = {"preparar": [], "acompanhar": []}
    for d in diseases or []:
        chave = (d.get("acao") or {}).get("chave")
        if chave in por_acao:
            por_acao[chave].append(d)

    def nome(d, negrito=True):
        texto = f"{d['rotulo']} ({d['cientifico']})" if d.get("cientifico") else d["rotulo"]
        return f"🍄 *{texto}*" if negrito else f"🍄 {texto}"

    lines = cabecalho + _linhas_clima()
    if not diseases:
        if mostrar_secao_doencas:
            lines += ["", "✅ Nenhuma doença em atenção ou perigo nesta fazenda no momento."]
        return "\n".join(lines + ([] if ponto_clima else _RODAPE_TEXTO))

    lines += [_WHATSAPP_SEPARADOR, "", "⚠️ *DOENÇAS EM ATENÇÃO / PERIGO*"]
    for d in diseases:
        lines += ["", nome(d), f"Esporos no ar: {_QUANTIDADE_ESPOROS.get(d['status'], d['status'])}"]
        previsao_risco = d.get("previsao_risco")
        if previsao_risco:
            lines.append("Risco de infecção: " + " · ".join(
                f"{_RISCO_EMOJI.get(p['risco'], '⚪')} {p['data_fmt']}" for p in previsao_risco))
        elif _risco_label(d.get("risco")):
            lines.append(f"Risco de infecção: {_RISCO_EMOJI.get(d.get('risco'), '')} {_risco_label(d.get('risco'))}")

    if por_acao["preparar"] or por_acao["acompanhar"]:
        lines += ["", _WHATSAPP_SEPARADOR, "", "*RECOMENDAÇÕES*:"]
    if por_acao["preparar"]:
        lines += ["", "🔴 *ENTRAR COM APLICAÇÃO*:"]
        for d in por_acao["preparar"]:
            lines += ["", f"🍄 *{d['rotulo']}*" + (f" ({d['cientifico']})" if d.get("cientifico") else "")]
            biologicos_itens = d["biologicos"]["itens"][:3] if d.get("biologicos") else None
            quimicos_itens = d["quimicos"]["itens"][:3] if d.get("quimicos") else None
            if biologicos_itens or quimicos_itens:
                lines.append("")
            if biologicos_itens:
                lines.append("*Biológicos*: " + "; ".join(_fmt_ingrediente(p, d["classe_label"]) for p in biologicos_itens))
            if quimicos_itens:
                lines.append("*Químicos*: " + "; ".join(_fmt_ingrediente(p, d["classe_label"]) for p in quimicos_itens))
            if (d.get("nota") or "").strip():
                lines += ["", f"*Sugestão OneAgro*: {d['nota'].strip()}"]
    if por_acao["acompanhar"]:
        lines += ["", "🟡 *ACOMPANHAR*"]
        lines += [nome(d, negrito=False) for d in por_acao["acompanhar"]]

    lines += ["", _WHATSAPP_SEPARADOR, "✅ Antes de aplicar: confirme estádio, sintomas no campo, registro e bula do produto."]
    return "\n".join(lines + _RODAPE_TEXTO).strip()


def _site_whatsapp_destinations(site):
    """Lista de (phone, rotulo) que devem receber relatorio dessa fazenda --
    gerada a partir do cadastro de usuario (`get_site_whatsapp_recipients`:
    quem tiver essa fazenda marcada na coluna "Receber relatorios" da aba
    Usuarios E ja tiver telefone cadastrado -- independente de admin ou de
    acesso normal a fazenda). O envio de verdade sai sempre do mesmo
    numero (o WhatsApp do administrador, pareado no servico
    whatsapp-bridge) -- nao tem mais "numero global" separado, ja que so
    existe um remetente agora."""
    return [(r["telefone"], r["username"]) for r in models.get_site_whatsapp_recipients(site)]


# Intervalo minimo entre 2 mensagens pro MESMO numero -- usado em 3
# lugares: entre destinatarios da MESMA fazenda no envio manual
# (`_enviar_whatsapp_manual_escalonado`) e no agendado
# (`_horario_efetivo_destinatario`), E entre fazendas DIFERENTES que
# mandam pro MESMO numero no agendado (`_horarios_efetivos_por_telefone`).
# Mandar pra' varios numeros NOVOS em sequencia rapida, ou mandar VARIAS
# mensagens novas pro MESMO numero em sequencia rapida (mesmo vindas de
# fazendas diferentes) -- mesmo com o espacamento de MIN_DELAY_MS do
# bridge entre cada mensagem individual -- e' um padrao de RAJADA que o
# WhatsApp tambem penaliza retendo a entrega. Constatado em 2026-09-16:
# numa fazenda com 5 destinatarios, so' o 1o (mandado na hora) chegou,
# os outros 4 (mandados em sequencia, minutos depois) ficaram presos em
# "Aguardando mensagem". Constatado de novo em 2026-09-17: um numero que
# recebe de VARIAS fazendas (9 fazendas, horarios auto-sugeridos so' 3
# min um do outro) toma a MESMA rajada, mesmo sem nenhuma fazenda ter
# mais de 1 destinatario. Espalhar por HORAS (nao so' segundos) quebra
# esse padrao de rajada nos dois casos.
# Substituido em 16/10/2026 (pedido do usuario): em vez de espalhar por
# horas, todo envio sai um de cada vez com 15s entre um e outro
# (`whatsapp.INTERVALO_ENTRE_ENVIOS_S`). 0 desliga o escalonamento por hora
# sem mexer na logica de agenda/dedup por telefone que usa esta constante.
RECIPIENT_STAGGER_HORAS = 0
JANELA_ENVIO_AGENDADO_MIN = 60
# Nenhum envio AUTOMATICO sai antes disso (minutos do dia, Cuiaba) -- a
# primeira leitura de clima do dia e' as 04:45 (weather_forecast.
# HORARIOS_LEITURA); antes de 5h30 o relatorio sairia com o clima das
# 17h45 do dia anterior. Pedido do usuario (15/10/2026). Horario configurado
# antes disso passa a valer 5h30 (o escalonamento por destinatario/
# telefone continua somando a partir dai').
ENVIO_AUTOMATICO_MINIMO_MIN = 5 * 60 + 30


def _all_farm_produtos_cached():
    """Cache por requisicao (ver `_fungicida_ordem_all_cached`) de
    `models.get_all_farm_produtos()` -- `_farm_produtos_estoque` e'
    chamado uma vez POR FAZENDA na aba Recomendacoes, reabrindo conexao
    pra reler o produto de TODAS as fazendas a cada chamada."""
    val = getattr(g, "_all_farm_produtos", None)
    if val is None:
        val = models.get_all_farm_produtos()
        g._all_farm_produtos = val
    return val


def _farm_produtos_estoque(site, safra):
    """{"quimico": [...], "biologico": [...]} com os itens que a fazenda
    ja tem comprado (aba Recomendacoes > Produtos Fazenda -- mesma
    secao Folha da aba Fazendas, momento "folha") -- sem `safra` (envio
    agendado), junta os itens das duas safras."""
    existentes = _all_farm_produtos_cached().get(site, {})
    safras_a_considerar = [safra] if safra else [s for s, _ in models.SAFRAS]
    produtos = {}
    for tipo in models.TIPOS_PRODUTO:
        itens = []
        for s in safras_a_considerar:
            itens.extend(existentes.get((s, "folha", tipo), []))
        produtos[tipo] = itens
    return produtos


def _farm_plantio_aplicacoes_estoque(site, safra):
    """(plantio_linhas, aplicacoes_linhas) pro PDF -- mesma logica de uniao
    entre safras que `_farm_produtos_estoque` ja faz quando `safra` e' None
    (envio agendado, sem uma safra especifica escolhida)."""
    plantio_por_safra = models.get_all_farm_plantio().get(site, {})
    aplicacoes_por_safra = models.get_all_farm_aplicacoes().get(site, {})
    safras_a_considerar = [safra] if safra else [s for s, _ in models.SAFRAS]
    plantio, aplicacoes = [], []
    for s in safras_a_considerar:
        plantio.extend(plantio_por_safra.get(s, []))
        aplicacoes.extend(aplicacoes_por_safra.get(s, []))
    return plantio, aplicacoes


def _no_brasil(lat, lon):
    """Sinal de celular so' no Brasil (mapas da Anatel; pedido do Alan,
    01/11/2026) -- ponto solto (clique no mapa, lavoura de cliente) pelo
    contorno dos paises cadastrados."""
    return countries.detectar_pais_por_coordenada(lat, lon) == countries.DEFAULT_COUNTRY


def _sinal_das_fazendas(sites):
    """site -> sinal de celular (`sinal_celular.estimar`) das fazendas
    cadastradas no Brasil -- fazenda de outro pais fica de fora. As
    frequencias que faltam sao consultadas em segundo plano."""
    coords = _coords_all()
    paises = models.get_all_site_countries()
    resultado, faltando = {}, []
    for site in sites:
        if site not in coords or paises.get(site, countries.DEFAULT_COUNTRY) != countries.DEFAULT_COUNTRY:
            continue
        lat, lon = coords[site]
        sinal = sinal_celular.estimar(lat, lon, buscar_frequencias=False)
        resultado[site] = sinal
        if sinal and any(o["nivel"] != "sem" for o in sinal) and sinal_celular.frequencias_salvas(lat, lon) is None:
            faltando.append((lat, lon))
    sinal_celular.buscar_frequencias_em_segundo_plano(faltando)
    return resultado


def _historico_doenca(site, doenca_en, dias=30):
    """Serie diaria de esporos pro grafico do PDF. Fazenda real: as
    leituras dela (`data_reader.get_site_disease_history`). Fazenda
    estimada (Mapa Interpolado / lavoura de cliente): o mesmo IDW dia a
    dia da aba Graficos, a partir das fazendas reais dentro do raio
    (pedido do Alan, 01/11/2026), terminando no dia da leitura mais
    recente dessas vizinhas."""
    vf = models.get_virtual_farm(site)
    if not vf:
        return data_reader.get_site_disease_history(site, doenca_en, dias=dias)
    if vf.get("tipo") == "clima":
        return []
    vizinhas = virtual_farms.estacoes_no_raio(vf["lat"], vf["lon"], vf["raio_km"], data_reader.read_site_coordinates())
    lookup = data_reader.build_disease_concentration_lookup(data_reader.read_spore_counts())
    por_vizinha = {real: {h["data"]: h for h in lookup.get((real, doenca_en), [])} for real, _ in vizinhas}
    com_dado = [(max(m), real) for real, m in por_vizinha.items() if m]
    if not com_dado:
        return []
    ultima_iso, real_mais_recente = max(com_dado)
    limites = {k: por_vizinha[real_mais_recente][ultima_iso].get(k) for k in ("warn", "danger", "maximo")}
    ultima = datetime.fromisoformat(ultima_iso).date()
    dias_iso = [(ultima - timedelta(days=dias - 1 - i)).isoformat() for i in range(dias)]
    serie = virtual_farms.interpolar_serie_diaria(
        vizinhas, dias_iso, lambda real, dia: (por_vizinha.get(real, {}).get(dia) or {}).get("concentracao"),
    )
    return [
        {"data": dia, "concentracao": round(v, 1) if v is not None else None, **limites}
        for dia, v in zip(dias_iso, serie)
    ]


def _nome_arquivo(tipo, ext, nome=None, com_hora=False):
    """Nome padrao dos arquivos baixados (pedido do Alan, 10/11/2026):
    OneAgro_<Tipo>[_<Nome>]_<AAAA-MM-DD>[_<HHhMM>].<ext>, sem acento nem espaco."""
    agora = weather_forecast._agora_cuiaba()
    partes = ["OneAgro", tipo]
    if nome:
        limpo = unicodedata.normalize("NFKD", nome)
        limpo = re.sub(r"[^A-Za-z0-9]+", "_", "".join(c for c in limpo if not unicodedata.combining(c))).strip("_")
        if limpo:
            partes.append(limpo[:60])
    partes.append(agora.strftime("%Y-%m-%d_%Hh%M") if com_hora else agora.strftime("%Y-%m-%d"))
    return "_".join(partes) + "." + ext


def _build_site_pdf(
    site, diseases, weather, produtos, cultura, safra, leitura_bioscout=None,
    mostrar_secao_doencas=True, anotacao=None, riscos_climaticos=None,
):
    """Gera o mesmo PDF do botao "Recomendacao (PDF)" -- usado tanto pelo
    download manual (`recommendation_pdf`) quanto pelo envio automatico
    junto do WhatsApp (`_send_site_whatsapp`). `safra=None` (envio
    agendado, sem uma safra especifica) usa a uniao das duas safras pros
    dados de plantio/aplicacao, e um rotulo generico no lugar do nome da
    safra. `leitura_bioscout` (dd/mm/aa, ja formatada) e' a data da
    ultima leitura de doenca do dispositivo BioScout -- None quando nao
    houver nenhuma (ponto "so clima" da aba Alertas Clima, por exemplo).
    `mostrar_secao_doencas=False` omite a secao "Doencas em Atencao/
    Perigo" do PDF -- ver `export_pdf.build_recommendation_pdf`.
    `anotacao` (texto livre, ver `models.get_site_climate_note`) aparece
    logo apos o clima. `riscos_climaticos` (ver
    `app._riscos_climaticos_relevantes`) e' o aviso de risco climatico
    sem leitura confirmada, independente de `mostrar_secao_doencas`."""
    vf = models.get_virtual_farm(site)
    if not (vf and vf.get("tipo") == "clima"):
        riscos_climaticos = _com_doencas_manuais(site, safra, weather, riscos_climaticos)
    hoje = weather_forecast._agora_cuiaba().date()
    rosa = _rosa_ventos(site, [(hoje - timedelta(days=i)).isoformat() for i in range(30)])
    if weather and rosa:
        weather = {**weather, "vento_30d": rosa}
    for d in diseases:
        d["historico"] = _historico_doenca(site, d["doenca_en"], dias=30)
    plantio_linhas, aplicacoes_linhas = _farm_plantio_aplicacoes_estoque(site, safra)
    nome_fazenda = _nome_exibicao(site)
    safra_label = SAFRA_LABELS[safra] if safra else "todas as safras"
    rodape_data = f"Extraído em {weather_forecast._agora_cuiaba().strftime('%d/%m/%Y %H:%M')}"
    buffer = export_pdf.build_recommendation_pdf(
        nome_fazenda, safra_label, diseases, weather=weather, produtos=produtos,
        cultura=cultura, plantio_linhas=plantio_linhas, aplicacoes_linhas=aplicacoes_linhas,
        rodape_data=rodape_data, leitura_bioscout=leitura_bioscout,
        mostrar_secao_doencas=mostrar_secao_doencas, anotacao=anotacao,
        riscos_climaticos=riscos_climaticos, titulo_fazenda=_whatsapp_titulo(site),
        data_relatorio=weather_forecast._agora_cuiaba().strftime("%d/%m/%Y"),
        guias=_guias_relatorio(),
    )
    filename = _nome_arquivo("Relatorio", "pdf", nome_fazenda)
    return nome_fazenda, filename, buffer.getvalue()


def _guias_relatorio():
    """{doenca_en: {texto, objetivo, fonte}} do Guia de manejo (os mesmos itens da aba Manejo e Fungicidas) pro
    "Sintomas iniciais / Objetivo da verificação" do PDF da fazenda (pedido do Alan, 16/11/2026)."""
    guias = getattr(g, "_guias_relatorio", None)
    if guias is None:
        guias = {i["chave"]: i for _, itens in _secoes_guia_manejo(_load_translations()) for i in itens}
        try:
            g._guias_relatorio = guias
        except RuntimeError:
            pass
    return guias


def _preparar_relatorio(site, safra=None):
    """Dados do relatorio de uma fazenda (texto/PDF): o mesmo que o envio
    por WhatsApp usa -- tambem a aba Relatorios do app."""
    translations = _load_translations()
    raw_cards = _resolve_site_cards(site, translations)
    dias_sem_leitura = _dias_sem_leitura(raw_cards)
    leitura_bioscout = models.fmt_data_br(max((c["data"] for c in raw_cards), default=None))
    culturas_by_site = models.get_all_farm_culturas()
    cultura = _cultura_label(site, safra, culturas_by_site)
    vf = models.get_virtual_farm(site)
    is_virtual = vf is not None
    is_clima_point = is_virtual and vf.get("tipo") == "clima"
    bloqueado = _nivel_dados_site(site, raw_cards) == "bloqueado"
    # Sem secao de doenca no relatorio (texto/PDF) quando nao ha'
    # monitoramento de doenca de verdade acontecendo -- ponto "so clima"
    # (nunca monitora) ou fazenda real com estacao sem leitura ha muito
    # tempo (dado velho demais pra confiar) -- senao o relatorio parece
    # dizer "tudo tranquilo" quando na verdade a fazenda nao foi checada.
    mostrar_secao_doencas = not is_clima_point and not bloqueado
    coords = _weather_coords_all()
    weather = _get_weather_for_site(site, coords)
    riscos_climaticos = []
    if bloqueado:
        diseases = []
        # Sem leitura confirmada pra montar "Doencas em Atencao/Perigo",
        # mas o risco CLIMATICO (so' clima x germinacao, nunca depende
        # do sensor) continua valido -- avisa mesmo sem confirmar a
        # doenca, pedido explicito do usuario.
        riscos_climaticos = _riscos_climaticos_relevantes(raw_cards, weather, site, safra, sem_leitura=True)
    else:
        cards_by_site = _filter_cards_by_cultura(
            {site: raw_cards}, culturas_by_site, models.get_doenca_culturas(), safra=safra
        )
        cards = cards_by_site.get(site, [])
        notes = models.get_all_recommendation_notes()
        diseases = _build_site_diseases(site, cards, notes, cultura=cultura)

    for d in diseases:
        d["risco"] = _calc_risco_germinacao(d, weather)
        d["previsao_risco"] = _calc_previsao_risco_germinacao(d, weather)
    _com_nivel_acao(diseases)
    if not bloqueado and not is_clima_point:
        riscos_climaticos = _riscos_climaticos_sem_alerta(cards, weather, diseases, site, safra)
    produtos = _farm_produtos_estoque(site, safra)
    return {"raw_cards": raw_cards, "dias_sem_leitura": dias_sem_leitura, "leitura_bioscout": leitura_bioscout,
            "cultura": cultura, "is_virtual": is_virtual, "is_clima_point": is_clima_point, "bloqueado": bloqueado,
            "mostrar_secao_doencas": mostrar_secao_doencas, "weather": weather, "diseases": diseases,
            "riscos_climaticos": riscos_climaticos, "produtos": produtos}


def _texto_relatorio(site, safra=None, ctx=None):
    """Texto do relatorio da fazenda, igual ao do WhatsApp."""
    ctx = ctx or _preparar_relatorio(site, safra)
    safra_label = SAFRA_LABELS[safra] if safra else "todas as safras"
    plantio_linhas, aplicacoes_linhas = _farm_plantio_aplicacoes_estoque(site, safra)
    return _format_whatsapp_message(
        site, ctx["diseases"], weather=ctx["weather"], produtos=ctx["produtos"], is_virtual=ctx["is_virtual"],
        cultura=ctx["cultura"], safra_label=safra_label, plantio_linhas=plantio_linhas,
        aplicacoes_linhas=aplicacoes_linhas, leitura_bioscout=ctx["leitura_bioscout"],
        mostrar_secao_doencas=ctx["mostrar_secao_doencas"], riscos_climaticos=ctx["riscos_climaticos"],
        vento_dia=_rosa_ventos(site, [weather_forecast._agora_cuiaba().date().isoformat()]) if ctx["is_clima_point"] else None,
        ponto_clima=ctx["is_clima_point"],
    )


_SCHEDULER_STATE_KEY = "whatsapp_scheduler_state"


def _horario_efetivo_destinatario(hora_site, tipo, idx):
    """(hora, minuto) em que o destinatario de indice `idx` (0 = primeiro
    de `_site_whatsapp_destinations`, ordem alfabetica) dessa fazenda
    deve receber o envio agendado -- o horario configurado pra' essa
    fazenda/tipo ("texto" ou "pdf") mais `idx * RECIPIENT_STAGGER_HORAS`.
    Mandar pra' varios destinatarios NOVOS da MESMA fazenda em sequencia
    rapida e' rajada (ver RECIPIENT_STAGGER_HORAS) mesmo respeitando o
    espacamento entre mensagens individuais do bridge -- por isso cada
    destinatario ganha seu proprio horario, nao so' os das fazendas
    diferentes. Clampado em 23h59 (nunca ultrapassa o dia) -- uma
    fazenda com base tarde + muitos destinatarios fica com os ultimos
    todos as 23h59 em vez de nunca disparar (hora >= 24 nunca bateria
    com `agora_hm`, travando pra sempre)."""
    base_minutos = max(hora_site[tipo] * 60 + hora_site[f"{tipo}_min"], ENVIO_AUTOMATICO_MINIMO_MIN)
    total_minutos = min(base_minutos + idx * RECIPIENT_STAGGER_HORAS * 60, 23 * 60 + 59)
    return total_minutos // 60, total_minutos % 60


def _horarios_efetivos_por_telefone(candidatos):
    """Recebe a lista de candidatos de hoje (cada um com `telefone` e
    `desejado_min`, minutos desde meia-noite) e devolve a MESMA lista
    com `efetivo_min` preenchido -- agrupa por telefone, ordena pelo
    horario desejado de cada um, e caminha em sequencia garantindo pelo
    menos `RECIPIENT_STAGGER_HORAS` de intervalo entre 2 itens
    consecutivos do MESMO numero, sejam eles de fazendas diferentes ou
    da mesma fazenda. So' EMPURRA pra frente (nunca antecipa) -- itens
    ja' bem espacados (fazendas com horarios bem diferentes configurados
    a mao) mantem o horario configurado deles. Constatado em 2026-09-17:
    um numero que recebe relatorio de VARIAS fazendas (ex.: 9 fazendas,
    cada uma com seu proprio horario auto-sugerido so' 3 minutos
    diferente da vizinha) tomava uma rajada de varias mensagens em
    poucos minutos -- rajada o suficiente pro WhatsApp reter a entrega,
    mesmo sem nenhuma fazenda tendo mais de 1 destinatario (esse outro
    caso, dentro da MESMA fazenda, ja' e' tratado por
    `_horario_efetivo_destinatario`, que so' calcula o horario
    "desejado" de entrada aqui)."""
    por_telefone = {}
    for c in candidatos:
        por_telefone.setdefault(c["telefone"], []).append(c)
    for telefone, itens in por_telefone.items():
        itens.sort(key=lambda c: c["desejado_min"])
        efetivo_anterior = None
        for item in itens:
            efetivo = item["desejado_min"]
            if efetivo_anterior is not None:
                efetivo = max(efetivo, efetivo_anterior + RECIPIENT_STAGGER_HORAS * 60)
            efetivo = min(efetivo, 23 * 60 + 59)
            efetivo_anterior = efetivo
            item["efetivo_min"] = efetivo
    return candidatos


_NDVI_SCHEDULER_STATE_KEY = "ndvi_scheduler_state"


def _load_ndvi_scheduler_tentados(today):
    """Mesmo padrao de `_load_scheduler_enviados` (fazendas ja' TENTADAS
    hoje pelo agendamento de NDVI, sucesso ou nao -- ver
    `_run_scheduled_ndvi_sends`), so' que numa chave de settings
    separada, pra' nao interferir no dedupe do envio de relatorio."""
    bruto = models.get_setting(_NDVI_SCHEDULER_STATE_KEY)
    if bruto:
        try:
            estado = json.loads(bruto)
        except ValueError:
            estado = {}
        if estado.get("date") == today.isoformat():
            return set(estado.get("tentados", []))
    return set()


def _salvar_ndvi_scheduler_tentados(today, tentados):
    models.set_setting(_NDVI_SCHEDULER_STATE_KEY, json.dumps({"date": today.isoformat(), "tentados": sorted(tentados)}))


def _run_scheduled_ndvi_sends():
    """Roda a cada minuto (`_whatsapp_scheduler_loop`) -- pra cada
    fazenda com agendamento de NDVI ativo (`models.get_all_ndvi_agendamentos`,
    aba NDVI) cuja `proxima_execucao` ja' chegou E a hora atual bate com
    o horario individual dessa fazenda (`agendamento["hora"]` -- pedido
    explicito do usuario, pra poder espalhar os envios ao longo do dia
    em vez de todas as fazendas mandarem no mesmo horario), busca a
    melhor cena disponivel (nuvens <= `NDVI_AGENDAMENTO_COBERTURA_MAXIMA`%,
    mais estrito que o preview manual) e, se for uma cena NOVA (data
    ainda nao salva no historico dessa fazenda --
    `models.ndvi_historico_tem_data`, evita reenviar a MESMA foto quando
    nenhuma cena nova apareceu desde o ultimo ciclo, comum dado o
    revisit de ~5 dias do Sentinel-2), salva na galeria/fazenda (mesma
    sequencia de `confirmar_ndvi_preview`) e manda por WhatsApp pros
    telefones marcados como ativos (`models.get_ndvi_ativos`). Sempre
    avanca `proxima_execucao` no final (sucesso, erro ou "nada novo") --
    nunca fica preso tentando todo dia, retoma o ciclo normal na proxima
    data agendada. Tentativa (nao envio) e' marcada uma vez por dia
    (`_load_ndvi_scheduler_tentados`), igual ao agendador de relatorio,
    pra' sobreviver a reinicio no meio da hora sem reprocessar quem ja'
    foi tentado hoje -- so' marca DEPOIS que a hora certa chegar (senao
    ficaria preso "tentado" o dia inteiro antes mesmo do horario
    configurado)."""
    hoje = datetime.now(timezone.utc).date()
    hora_atual = datetime.now().hour
    tentados = _load_ndvi_scheduler_tentados(hoje)
    existentes = models.fazendas_existentes()
    for site, agendamento in models.get_all_ndvi_agendamentos().items():
        if existentes is not None and site not in existentes:
            continue
        if site in tentados or agendamento["proxima_execucao"] > hoje or agendamento["hora"] != hora_atual:
            continue
        try:
            cars_kml = models.get_farm_ndvi_cars_kml(site)
            if cars_kml:
                lista_de_aneis_por_car = [ndvi_service.parse_kml_poligono(kml) for kml in cars_kml]
                resultado, erro = ndvi_service.buscar_ndvi(
                    lista_de_aneis_por_car, data_alvo=hoje,
                    cobertura_maxima=models.get_ndvi_nuvens().get(site, NDVI_AGENDAMENTO_COBERTURA_MAXIMA),
                )
                if resultado and not models.ndvi_historico_tem_data(site, resultado["data"].isoformat()):
                    chuva, vento = _chuva_vento_ultimos_30_dias(site, resultado["data"])
                    imagem = ndvi_service.desenhar_informacoes(
                        resultado["imagem"], resultado["data"], chuva_acumulada_mm=chuva, vento_predominante=vento
                    )
                    thumbnail = ndvi_service.gerar_thumbnail(imagem)
                    models.add_farm_ndvi_historico(
                        site, resultado["data"].isoformat(), imagem, resultado["cobertura_nuvens"], thumbnail
                    )
                    models.save_farm_ndvi_image(site, imagem)
        except Exception:
            pass  # nunca deixa o loop do agendador morrer -- tenta de novo no proximo ciclo
        finally:
            models.avancar_ndvi_agendamento(site, hoje)
            tentados.add(site)
            _salvar_ndvi_scheduler_tentados(hoje, tentados)


# ---------------------------------------------------------------------------
# Copia diaria no Google Drive (pedido do Alan, 26/11/2026; no lugar do WhatsApp): todo dia no horario de
# Programação de Envios, os arquivos que o PLANO de cada fazenda libera (PDF, TXT e/ou NDVI novo; pontos so' clima
# fora) vao pra "Relatórios OneAgro/<PDF|TXT|NDVI>/<cliente>" do Google Drive conectado em Gerenciar Exportações.
HORA_GOOGLE_DRIVE = 5  # padrao; o Master muda em Programação de Envios (setting gdrive_hora)
ARQUIVOS_DRIVE = (("drive_pdf", "PDF"), ("drive_txt", "TXT"), ("drive_ndvi", "NDVI"))


def _hora_google_drive():
    try:
        hora = int(models.get_setting("gdrive_hora") or HORA_GOOGLE_DRIVE)
    except ValueError:
        hora = HORA_GOOGLE_DRIVE
    return hora if 0 <= hora <= 23 else HORA_GOOGLE_DRIVE


def _arquivos_drive_da_fazenda(site):
    """Subpastas (PDF/TXT/NDVI) que vao pro Drive dessa fazenda: as que o plano dela libera em Planos e Valores
    (pedido do Alan, 26/11/2026). Sem plano = nada."""
    nome = _plano_da_fazenda(site).get("nome")
    if not nome:
        return []
    planos = getattr(g, "_planos_por_nome", None)
    if planos is None:
        planos = g._planos_por_nome = {p["nome"]: p for p in models.get_planos()}
    recursos = (planos.get(nome) or {}).get("recursos") or []
    return [pasta for chave, pasta in ARQUIVOS_DRIVE if chave in recursos]


def _cliente_drive_da_fazenda(site):
    """Nome da pasta do cliente dentro de PDF/TXT/NDVI: grupo economico, senao o cliente dono (nome completo ou
    usuario), senao o 1o usuario ligado a ela, senao "Sem cliente"."""
    grupo = _grupo_economico_da_fazenda(site)
    if grupo:
        return grupo
    dono = models.donos_das_fazendas_clientes().get(site)
    if dono:
        cad = models.get_cadastro_do_usuario(dono) or {}
        usuario = models.get_user_by_id(dono)
        nome = cad.get("nome_completo") or (usuario["username"] if usuario else "")
        if nome:
            return nome
    ligados = models.usuarios_ligados_a_fazenda(site)
    if ligados:
        return ligados[0]["username"]
    return "Sem cliente"
_trava_google_drive = threading.Lock()


def _google_drive_conectado():
    return google_drive.configurado() and bool(models.get_setting("gdrive_refresh_token"))


def _status_google_drive():
    try:
        return json.loads(models.get_setting("gdrive_status") or "{}")
    except ValueError:
        return {}


def _salvar_status_google_drive(**campos):
    status = _status_google_drive()
    status.update(campos)
    models.set_setting("gdrive_status", json.dumps(status, ensure_ascii=False))


def _fazendas_google_drive():
    clima = {vf["site_name"] for vf in models.get_all_virtual_farms() if vf.get("tipo") == "clima"}
    existentes = models.fazendas_existentes()
    return sorted((s for s in _sites_ativos_para_admin()
                   if s not in clima and (existentes is None or s in existentes)), key=_ordem_fazenda)


def _enviar_relatorios_google_drive():
    """Gera e grava os arquivos de todas as fazendas. Um por vez (trava): "Enviar agora" no meio do envio
    automatico nao roda em dobro. NDVI so' quando a imagem mais recente da fazenda e' nova (setting
    `gdrive_ndvi_enviados` = {fazenda: id do historico ja' gravado})."""
    if not _trava_google_drive.acquire(blocking=False):
        return False
    try:
        agora = _agora_cuiaba_dt()
        _salvar_status_google_drive(andamento=True, inicio=agora.strftime("%Y-%m-%d %H:%M"), fim=None,
                                    pdf=0, txt=0, ndvi=0, fazendas=0, erros=[])
        refresh = models.get_setting("gdrive_refresh_token")
        try:
            pastas = google_drive.pastas(google_drive.token_de_acesso(refresh))
        except google_drive.ErroDrive as e:
            _salvar_status_google_drive(andamento=False, fim=_agora_cuiaba_dt().strftime("%Y-%m-%d %H:%M"),
                                        erros=[f"Conexão com o Google Drive: {e}"])
            return False
        try:
            ndvi_enviados = json.loads(models.get_setting("gdrive_ndvi_enviados") or "{}")
        except ValueError:
            ndvi_enviados = {}
        hoje = agora.strftime("%Y-%m-%d")
        cont, erros = {"pdf": 0, "txt": 0, "ndvi": 0}, []
        try:
            por_fazenda = json.loads(models.get_setting("gdrive_por_fazenda") or "{}")
        except ValueError:
            por_fazenda = {}
        sites = _fazendas_google_drive()
        subpastas = {}  # (PDF|TXT|NDVI, cliente) -> id, criada uma vez por envio

        def pasta(token, tipo, cliente):
            if (tipo, cliente) not in subpastas:
                subpastas[(tipo, cliente)] = google_drive.subpasta(token, cliente, pastas[tipo])
            return subpastas[(tipo, cliente)]
        for site in sites:
            nome = _nome_exibicao(site)
            arquivos = _arquivos_drive_da_fazenda(site)  # o plano da fazenda decide (26/11/2026)
            if not arquivos:
                continue
            gravados = []
            try:
                cliente = _cliente_drive_da_fazenda(site)
                token = google_drive.token_de_acesso(refresh)
                ctx = None
                if "TXT" in arquivos or "PDF" in arquivos:
                    ctx = _preparar_relatorio(site)
                if "TXT" in arquivos:
                    texto = _texto_relatorio(site, None, ctx)
                    google_drive.enviar_arquivo(token, pasta(token, "TXT", cliente), _nome_arquivo("Relatorio", "txt", nome),
                                                texto.encode("utf-8"), "text/plain; charset=utf-8")
                    cont["txt"] += 1
                    gravados.append("TXT")
                if "PDF" in arquivos and not ctx["bloqueado"]:
                    # Fazenda sem leitura recente: so' o texto.
                    _nome, arquivo_pdf, pdf = _build_site_pdf(
                        site, ctx["diseases"], ctx["weather"], ctx["produtos"], ctx["cultura"], None,
                        leitura_bioscout=ctx["leitura_bioscout"], mostrar_secao_doencas=ctx["mostrar_secao_doencas"],
                        riscos_climaticos=ctx["riscos_climaticos"])
                    google_drive.enviar_arquivo(token, pasta(token, "PDF", cliente), arquivo_pdf, pdf, "application/pdf")
                    cont["pdf"] += 1
                    gravados.append("PDF")
                historico = models.get_farm_ndvi_historico(site) if "NDVI" in arquivos else []
                if historico and ndvi_enviados.get(site) != historico[0]["id"]:
                    item = historico[0]
                    imagem = models.get_farm_ndvi_historico_imagem(item["id"], site)
                    if imagem:
                        arquivo = _nome_arquivo("NDVI", "png", nome).replace(hoje, item["data_alvo"][:10])
                        google_drive.enviar_arquivo(token, pasta(token, "NDVI", cliente), arquivo, imagem, "image/png")
                        cont["ndvi"] += 1
                        gravados.append("NDVI")
                        ndvi_enviados[site] = item["id"]
                        models.set_setting("gdrive_ndvi_enviados", json.dumps(ndvi_enviados))
            except Exception as e:
                erros.append(f"{nome}: {e}")
            if gravados:
                por_fazenda[site] = {"em": _agora_cuiaba_dt().strftime("%Y-%m-%d %H:%M"), "arquivos": gravados}
                models.set_setting("gdrive_por_fazenda", json.dumps(por_fazenda, ensure_ascii=False))
            _salvar_status_google_drive(fazendas=len(sites), erros=erros[:30], **cont)
        models.set_setting("gdrive_ultimo_dia", hoje)
        _salvar_status_google_drive(andamento=False, fim=_agora_cuiaba_dt().strftime("%Y-%m-%d %H:%M"),
                                    fazendas=len(sites), erros=erros[:30], **cont)
        return True
    finally:
        _trava_google_drive.release()


def _google_drive_em_segundo_plano():
    def rodar():
        with app.app_context():
            try:
                _enviar_relatorios_google_drive()
            except Exception as e:
                _salvar_status_google_drive(andamento=False, erros=[f"Falha: {e}"])
    threading.Thread(target=rodar, daemon=True).start()


def _google_drive_agendado():
    """No loop do agendador: a partir das 5:00 de Cuiaba, uma vez por dia. Falha de conexao tenta de novo no
    maximo a cada 30 min. O QAP (banco copiado da producao) nunca grava sozinho."""
    if AMBIENTE_QAP or not _google_drive_conectado():
        return
    agora = _agora_cuiaba_dt()
    if agora.hour < _hora_google_drive() or models.get_setting("gdrive_ultimo_dia") == agora.strftime("%Y-%m-%d"):
        return
    tentativa = models.get_setting("gdrive_tentativa")
    if tentativa:
        try:
            if agora.replace(tzinfo=None) - datetime.fromisoformat(tentativa).replace(tzinfo=None) < timedelta(minutes=30):
                return
        except ValueError:
            pass
    models.set_setting("gdrive_tentativa", agora.isoformat())
    _google_drive_em_segundo_plano()


# --- Inteligencia Fitossanitaria, etapa E1 (aprovada pelo Alan, 09/12/2026; PLANO_INTELIGENCIA_FITOSSANITARIA.md) ---
HORA_FITO = 5  # Cuiaba: depois da leitura de clima das 04:45
ESPERA_BUSCA_BIOSCOUT_S = 20 * 60


def _fito_fazendas():
    """Fazendas que o motor acompanha: as ativas que existem no Brasil, menos os pontos so' clima (pais escolhido na
    fazenda; sem escolha, pela coordenada -- mesma regra de Doenças e Culturas)."""
    clima = {v["site_name"] for v in models.get_all_virtual_farms() if v.get("tipo") == "clima"}
    pais_por_site, coords = models.get_all_site_countries(), _coords_all()

    def no_brasil(site):
        if site in pais_por_site:
            return pais_por_site[site] == "BR"
        c = coords.get(site)
        return ((countries.detectar_pais_por_coordenada(*c) if c else None) or countries.DEFAULT_COUNTRY) == "BR"
    return [s["site_name"] for s in models.get_all_sites() if s["site_name"] not in clima and no_brasil(s["site_name"])]


# Oidio nao precisa de agua na folha (agua livre ate' atrapalha): no motor, "horas de molhamento" vira horas
# seguidas de umidade alta (UR >= a minima, sem chuva). Provisorio, pendencia P4 (pedido do Alan, 10/12/2026).
FITO_HORAS_UR_SEM_MOLHAMENTO = 6
_FITO_CAMPOS_GERM = ("temp_min", "temp_max", "ur_min", "molhamento_min_h")


def _fito_doencas_brasil():
    """Doencas do grupo "Brasil" de Doenças e Culturas (pedido do Alan, 10/12/2026: todas tem os indices) com a
    germinacao e as culturas de la': {doenca_en: {temp_min, temp_max, ur_min, molhamento_min_h, agua_livre_inibe,
    culturas, origem, busca}}. Campo em branco la' vem da pesquisa do site (`_buscar_germinacao`); oidio sem horas
    de molhamento usa `FITO_HORAS_UR_SEM_MOLHAMENTO`."""
    info = models.get_all_disease_info()
    pais_da_doenca, _ordem = _pais_de_cada_doenca(info, models.get_doenca_paises())
    nome_brasil = _chave_alfabetica(countries.get_country("BR")["nome"])
    culturas = models.get_doenca_culturas()
    resultado = {}
    for en, d in info.items():
        if _chave_alfabetica(pais_da_doenca(en)) != nome_brasil:
            continue
        campos = {"temp_min": d.get("germ_temp_min"), "temp_max": d.get("germ_temp_max"),
                  "ur_min": d.get("germ_ur_min"), "molhamento_min_h": d.get("germ_molhamento_horas"),
                  "agua_livre_inibe": d.get("germ_agua_livre_inibe"), "culturas": sorted(culturas.get(en, ())),
                  "origem": "cadastro", "busca": None}
        faltando = [k for k in _FITO_CAMPOS_GERM if campos[k] is None]
        if faltando:
            busca, pesquisa = _buscar_germinacao(dict(d, display_name_en=en))
            if pesquisa:
                de_pesquisa = {"temp_min": pesquisa["temp_min"], "temp_max": pesquisa["temp_max"],
                               "ur_min": pesquisa["ur_min"], "molhamento_min_h": pesquisa["molhamento_horas"]}
                for k in faltando:
                    campos[k] = de_pesquisa[k]
                if len(faltando) == 4:
                    campos["agua_livre_inibe"] = pesquisa["agua_livre_inibe"]
                campos["origem"], campos["busca"] = "pesquisa", busca
            elif len(faltando) == 4:
                campos["agua_livre_inibe"] = None
        if campos["molhamento_min_h"] is None and campos["agua_livre_inibe"]:
            campos["molhamento_min_h"] = FITO_HORAS_UR_SEM_MOLHAMENTO
            campos["horas_ur"] = True
        resultado[en] = campos
    return resultado


models.fito_definir_fonte_cadastro(_fito_doencas_brasil)


def _fito_sincronizar_modelos():
    """Cria o modelo de cada doenca do Brasil e atualiza os que seguem Doenças e Culturas. Devolve o conjunto das
    doencas do Brasil (as que o motor processa)."""
    cadastro = _fito_doencas_brasil()
    models.fito_sincronizar_doencas(cadastro)
    return set(cadastro)


def _fito_resolver():
    """Ponto de clima de cada fazenda, na mesma ordem de `_completar_clima_horario`: estacao oficial (medido) e,
    de reserva, a Open-Meteo na coordenada de clima (na "interpolacao das 3", a coordenada da propria fazenda)."""
    coords_clima, coords_proprias = _weather_coords_all(), None
    ligacoes, pontos = {}, {}
    for site in _fito_fazendas():
        principal = reserva = None
        estacao = _estacao_oficial_do_site(site)
        if estacao:
            cc, codigo = estacao[0], estacao[1]
            chave = f"estacao:{cc}:{codigo}"
            pontos.setdefault(chave, {"chave": chave, "tipo": "estacao_oficial", "lat": None, "lon": None,
                                      "descricao": f"Estação oficial {codigo} ({cc})", "store_tipo": "estacoes",
                                      "store_chave": f"{cc}:{codigo}", "origem": "medido"})
            principal = chave
        latlon = coords_clima.get(site)
        if latlon and latlon[0] == INTERPOLACAO_SENTINEL:
            coords_proprias = coords_proprias if coords_proprias is not None else _coords_all()
            latlon = coords_proprias.get(site)
        if latlon:
            sk = weather_forecast.chave_ponto(*latlon)
            chave = f"om:{sk}"
            pontos.setdefault(chave, {"chave": chave, "tipo": "open_meteo", "lat": float(latlon[0]),
                                      "lon": float(latlon[1]), "descricao": f"Open-Meteo {sk.replace(',', ', ')}",
                                      "store_tipo": "pontos", "store_chave": sk, "origem": "modelo"})
            if principal:
                reserva = chave
            else:
                principal = chave
        if principal:
            ligacoes[site] = (principal, reserva)
    return ligacoes, pontos


def _fito_fontes_inoculo(doencas=None):
    """Fazendas e doencas da pressao de inoculo: fazenda real = None (as leituras dela); estimada = as fazendas
    reais no raio (o mesmo IDW da aba Graficos). Sempre as leituras completas (sem o corte por usuario)."""
    virtuais = {v["site_name"]: v for v in models.get_all_virtual_farms()}
    coords = data_reader.read_site_coordinates()
    fazendas = {}
    for site in _fito_fazendas():
        vf = virtuais.get(site)
        if not vf:
            fazendas[site] = None
        elif vf.get("lat") is not None and vf.get("lon") is not None:
            fazendas[site] = virtual_farms.estacoes_no_raio(vf["lat"], vf["lon"], vf.get("raio_km") or 0, coords)
    return {
        "doencas": sorted({m["doenca_en"] for m in models.fito_modelos(so_ativos=True)} & set(doencas or ())
                          if doencas is not None else {m["doenca_en"] for m in models.fito_modelos(so_ativos=True)}),
        "fazendas": fazendas,
        "lookup": data_reader.build_disease_concentration_lookup(data_reader._todas_leituras()),
        "hoje": _hoje_cuiaba().isoformat(),
    }


def _fito_buscar_bioscout():
    """Busca do BioScout antes do processamento (antes so' acontecia quando alguem abria uma tela). Espera
    terminar; devolve o erro da busca ou None."""
    if not _fetch_configured():
        return "busca do BioScout não configurada neste ambiente"
    _start_fetch_if_not_running()
    limite = time.time() + ESPERA_BUSCA_BIOSCOUT_S
    while _fetch_state["running"] and time.time() < limite:
        time.sleep(5)
    if _fetch_state["running"]:
        return "busca do BioScout ainda rodando depois de 20 min"
    return _fetch_state.get("last_error")


def _fito_rodada(tipo="diario", completo=False, disparado_por=None, buscar_bioscout=False, historico=False):
    """`historico` = antes, busca o clima que falta desde INICIO_HISTORICO na base de arquivo da Open-Meteo
    (rodada diaria e o botao "Buscar clima histórico")."""
    with app.app_context():
        extra = {}
        if buscar_bioscout:
            erro = _fito_buscar_bioscout()
            extra["bioscout"] = erro or "ok"
        doencas = _fito_sincronizar_modelos()
        proc = fito_proc.rodar(_fito_resolver, tipo=tipo, completo=completo, disparado_por=disparado_por,
                               extra=extra, fontes_inoculo=lambda: _fito_fontes_inoculo(doencas), doencas=doencas,
                               historico=(lambda pontos, progresso: fito_hist.buscar(
                                   pontos, _hoje_cuiaba().isoformat(), progresso)) if historico else None)
        if proc:
            models.fito_limpar_previsoes(
                (_hoje_cuiaba() - timedelta(days=models.FITO_PREVISAO_DIAS_DETALHE)).isoformat())
        if proc and tipo == "diario":
            models.set_setting("fito_ultimo_dia", _agora_cuiaba_dt().strftime("%Y-%m-%d"))
        return proc


def _fito_agendado():
    """No loop do agendador: a partir das 5:00 de Cuiaba, uma vez por dia (busca BioScout + clima diario).
    Falha tenta de novo no maximo a cada 30 min."""
    agora = _agora_cuiaba_dt()
    if (agora.hour < HORA_FITO or models.get_setting("fito_ultimo_dia") == agora.strftime("%Y-%m-%d")
            or fito_proc.estado()["rodando"]):
        return
    tentativa = models.get_setting("fito_tentativa")
    if tentativa:
        try:
            if agora.replace(tzinfo=None) - datetime.fromisoformat(tentativa).replace(tzinfo=None) < timedelta(minutes=30):
                return
        except ValueError:
            pass
    models.set_setting("fito_tentativa", agora.isoformat())

    def rodar():
        try:
            _fito_rodada(disparado_por="agendador", buscar_bioscout=True, historico=True)
        except Exception as exc:
            print(f"[inteligencia] processamento diario falhou: {exc}")
    threading.Thread(target=rodar, daemon=True).start()


def _whatsapp_scheduler_loop():
    """Roda a cada minuto, o dia inteiro -- o horario de cada envio
    (relatorio texto/PDF e NDVI agendado) agora e' individual por
    fazenda (`models.get_all_whatsapp_schedule_horarios`,
    `models.get_all_ndvi_agendamentos`), entao a checagem de "e' a hora
    certa?" mora DENTRO de cada uma dessas duas funcoes, nao mais aqui
    (antes havia um unico horario global pra tudo -- `models.get_whatsapp_send_hour()`
    continua existindo so' como default pra quem nunca customizou o
    horario de uma fazenda especifica). Roda numa thread de background
    PROPRIA (`threading.Thread`, sem nenhum request HTTP por tras) --
    `with app.app_context()` e' obrigatorio aqui: `_nome_exibicao` (usado
    em praticamente todo envio, texto e PDF) guarda cache em `flask.g`,
    que so' existe dentro de um app context. Sem isso, TODO envio
    agendado (a partir do momento em que `_nome_exibicao` passou a usar
    `g`) lancava `RuntimeError: Working outside of application context`
    logo no comeco de `_send_site_whatsapp` -- exececao sempre engolida
    pelo try/except abaixo (pra' nunca matar o loop), entao nenhum
    relatorio agendado saia' e NADA ficava registrado no log de falhas,
    ate' esse fix."""
    while True:
        with app.app_context():
            # Clima antes dos envios: no tick em que vira a janela de
            # leitura, o relatorio ja' sai com o dado novo.
            try:
                _atualizar_open_meteo_diario()
            except Exception:
                pass
            # Sem envio por WhatsApp (pedido do Alan, 26/11/2026): o agendador so' busca a imagem NDVI
            # nova de cada fazenda (vai pro Google Drive). QAP nunca busca sozinho.
            if not AMBIENTE_QAP:
                try:
                    _run_scheduled_ndvi_sends()
                except Exception:
                    pass  # nunca deixa o loop do agendador morrer
            try:
                agrofit_dados.atualizar_se_necessario()
            except Exception:
                pass
            try:
                sinal_celular.atualizar_se_necessario()
            except Exception:
                pass
            try:
                models.fazer_backup_diario()
            except Exception:
                pass
            try:
                _google_drive_agendado()
            except Exception:
                pass
            try:
                _fito_agendado()
            except Exception:
                pass
        time.sleep(60)


def _atualizar_open_meteo_diario():
    """Leitura cadenciada (04:45, 11:45 e 17:45 de Cuiaba, ver
    `weather_forecast.janela_de_leitura`) da previsao (Open-Meteo, MET
    Norway de backup) e das estacoes oficiais (INMET, DMC, SMN) pra toda
    fazenda -- a estacao de referencia (`_weather_coords_all`), as 3
    estacoes da opcao "interpolacao" e a coordenada propria. Se o servidor
    subir no meio de uma janela ainda nao lida, roda na hora. Depois,
    limpa os caches em memoria pra' Painel/Graficos refletirem a leitura
    nova."""
    if not weather_forecast.rodada_pendente():
        return
    coords_proprias = _coords_all()
    coordenadas = list(coords_proprias.values())
    for latlon in _weather_coords_all().values():
        if latlon[0] != INTERPOLACAO_SENTINEL:
            coordenadas.append(latlon)
            continue
        for par in latlon[1:]:
            country_code, codigo = par.split(":", 1)
            provider = countries.get_country(country_code)["station_provider"]
            estacao = next((e for e in provider.get_estacoes() if e["codigo"] == codigo), None)
            if estacao:
                coordenadas.append((estacao["lat"], estacao["lon"]))
    estacoes = {e for e in (_estacao_oficial_do_site(site) for site in coords_proprias) if e}
    weather_forecast.atualizar_todos(coordenadas, estacoes)
    _weather_cache.clear()
    _historico_horario_cache.clear()


login_manager = LoginManager(app)
login_manager.login_view = "login"
# Cookie de "Manter conectado" (ver /login) -- so' o navegador precisa
# ler/mandar de volta, nunca JS da propria pagina, entao HttpOnly (o
# Flask-Login nao liga por padrao) fecha uma via facil de roubo via
# XSS sem custo nenhum de funcionalidade.
app.config["REMEMBER_COOKIE_HTTPONLY"] = True


class User(UserMixin):
    def __init__(self, row):
        self.id = str(row["id"])
        self.username = row["username"]
        self.is_admin = bool(row["is_admin"])
        self.is_master = bool(row["is_master"])
        self.is_cliente = bool(row["is_cliente"])
        self.dados_desde = row["dados_desde"] if "dados_desde" in row.keys() else None


def _corte_leituras_do_usuario():
    """"Ver dados a partir de" do usuario logado (pedido do Alan, 18/11/2026) -- leituras de
    esporos antes dessa data nao aparecem pra ele (telas, graficos, PDF, Excel). Agendador e
    envios em segundo plano (sem requisicao) nunca cortam."""
    if not has_request_context():
        return None
    try:
        if not current_user.is_authenticated or current_user.is_master:
            return None
        return getattr(current_user, "dados_desde", None) or None
    except Exception:
        return None


data_reader.corte_leituras = _corte_leituras_do_usuario


@login_manager.user_loader
def load_user(user_id):
    row = models.get_user_by_id(user_id)
    return User(row) if row else None


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


# Niveis de acesso: Usuario (so' as fazendas liberadas), Administrador
# e Master (configuracoes gerais: "Editar
# cadastro", Exportar, Conexao WhatsApp, Fazendas ocultas...). So' o
# ALAN_MAURO_USERNAME designa quem e' Master, e ele e' sempre Master.
ALAN_MAURO_USERNAME = models.MASTER_PRINCIPAL
NIVEIS_ACESSO = {"usuario": "Usuário", "admin": "Administrador", "master": "Master"}


def _nivel_acesso(row):
    if row["is_master"]:
        return "master"
    return "admin" if row["is_admin"] else "usuario"


def master_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_master:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


# Abas do menu Configuracoes que o Master libera por nivel na aba Acessos
# (pedido do Alan, 19/10/2026) -- (chave, rotulo, endpoint da aba). As
# demais (Conexao WhatsApp, Exportar, Fazendas ocultas, Acessos) sao
# sempre so' Master.
ABAS_CONFIG = [
    ("usuarios", "Usuários", "admin_users"),
    ("doencas", "Doenças e Culturas", "admin_doencas"),
    ("fungicidas", "Manejo e Fungicidas", "admin_fungicidas"),
    ("mapa", "Mapa", "mapa"),
    ("mapa_interpolado", "Mapas de Estudo", "mapa_interpolado"),
    ("solo", "Mapas de Solo", "solo"),
    ("ndvi", "Mapas de NDVI", "ndvi"),
    ("envios", "Programação de Envios", "whatsapp_gerenciamento"),
]
_ACESSOS_KEY = "acessos_por_nivel"
# "mapa": a aba Mapa saiu do menu de cima e foi pra Configuracoes (pedido do Alan, 04/12/2026); todos continuam vendo
# ate' o Master tirar em Gerenciar Acessos. Acessos gravados antes disso (sem "_com_mapa") ganham o Mapa nos 2 niveis.
ACESSOS_PADRAO = {"admin": ["usuarios", "mapa", "mapa_interpolado"], "usuario": ["mapa"]}
_RANK_NIVEL = {"usuario": 0, "admin": 1, "master": 2}


def _acessos_por_nivel():
    acessos = getattr(g, "_acessos_por_nivel", None)
    if acessos is None:
        try:
            salvo = json.loads(models.get_setting(_ACESSOS_KEY) or "null") or {}
        except ValueError:
            salvo = {}
        acessos = g._acessos_por_nivel = {
            nivel: set(salvo.get(nivel, padrao)) for nivel, padrao in ACESSOS_PADRAO.items()
        }
        if salvo and not salvo.get("_com_mapa"):
            for abas in acessos.values():
                abas.add("mapa")
    return acessos


def pode_acessar_aba(chave):
    if not current_user.is_authenticated or getattr(current_user, "is_cliente", False):
        return False
    if current_user.is_master:
        return True
    return chave in _acessos_por_nivel()["admin" if current_user.is_admin else "usuario"]


def aba_required(chave):
    def decorator(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not pode_acessar_aba(chave):
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def _rank_atual():
    if current_user.is_master:
        return _RANK_NIVEL["master"]
    return _RANK_NIVEL["admin" if current_user.is_admin else "usuario"]


@app.context_processor
def _inject_abas_config():
    if not current_user.is_authenticated:
        return {"abas_config_permitidas": []}
    return {
        "pode_aba": pode_acessar_aba,
        "abas_config_permitidas": [c for c, _r, _e in ABAS_CONFIG if pode_acessar_aba(c)],
    }


@app.before_request
def _ensure_sites_synced():
    if request.endpoint in ("static", "service_worker"):
        return
    # Mantem a tabela "sites" alinhada com o CSV mais recente (novas fazendas
    # aparecem automaticamente na tela de permissoes) -- fazenda nova (site
    # que ainda nao existia na tabela) ja entra com a agenda padrao de
    # WhatsApp (Texto Seg/Qua/Sex, PDF Sex -- ver
    # `models.seed_default_whatsapp_schedule`).
    try:
        novos = models.sync_sites(read_sites())
        for site_name in novos:
            models.seed_default_whatsapp_schedule(site_name)
    except FileNotFoundError:
        pass
    _auto_detectar_paises_novos()
    _auto_detectar_estacoes_novas()
    _auto_detectar_solos_novos()


def _auto_detectar_estacoes_novas():
    """Fazenda (real ou virtual/estimada, qualquer tipo) com coordenada
    mas ainda sem estacao de referencia escolhida (nem por escolha manual
    do cliente, nem por deteccao anterior) tem a estacao oficial mais
    proxima escolhida e GRAVADA sozinha como padrao (`weather_station_overrides`)
    -- fica a criterio do cliente trocar depois (aba Fazendas/Alertas
    Clima) pra outra estacao ou pra "coordenada da propria fazenda"
    (reservado pra quem tem estacao meteorologica propria, ver
    `_weather_coords_all`). NUNCA sobrescreve uma escolha ja feita
    (manual ou automatica anterior) -- so' age em quem ainda nao tem
    nenhuma linha na tabela. Pais sem estacao oficial integrada ainda
    (a maioria da America do Sul alem de Brasil/Chile, ver
    `countries.estacoes_mais_proximas_global`) continua sem override
    nenhum -- nao ha' nada pra' escolher ainda, cai na coordenada da
    propria fazenda por falta de opcao melhor."""
    try:
        coords = _coords_all()
    except FileNotFoundError:
        return
    overrides = models.get_all_weather_station_overrides()
    site_countries = models.get_all_site_countries()
    for site, (lat, lon) in coords.items():
        if site in overrides:
            continue
        pais_fazenda = site_countries.get(site, countries.DEFAULT_COUNTRY)
        cache_pais = getattr(countries.get_country(pais_fazenda)["station_provider"], "_cache", None)
        if cache_pais is not None and not cache_pais["estacoes"]:
            # Catalogo do proprio pais ainda carregando (em segundo plano,
            # ver estacoes_cache_util) -- espera, senao gravaria de vez uma
            # estacao do pais vizinho que carregou primeiro.
            countries.get_country(pais_fazenda)["station_provider"].get_estacoes()
            continue
        candidatas = countries.estacoes_mais_proximas_global(lat, lon, pais_fazenda, n=1)
        if not candidatas:
            continue
        estacao = candidatas[0]
        models.set_weather_station_override(site, estacao["codigo"], estacao["country_code"])


def _auto_detectar_solos_novos():
    """Fazenda com coordenada mas ainda sem tipo de solo resolvido tem o
    tipo de solo detectado sozinho e GRAVADO (`models.set_site_solo`) --
    mesmo padrao de `_auto_detectar_paises_novos`, so' que aqui NAO ha'
    escolha manual nenhuma pra sobrepor depois (solo e' um fato fisico
    do local, nao uma preferencia do cliente). Tenta primeiro o Mapa de
    Solos do Brasil (`soil_service.tipo_solo_embrapa`, so' cobre o
    Brasil); se nao achar nada (fora do Brasil, ou area de agua), cai
    pro fallback global (`soilgrids_service.tipo_solo_soilgrids`).
    Grava o resultado mesmo quando os dois devolvem None ("sem dado
    disponivel"), pra marcar como ja' tentado e nunca mais refazer esse
    calculo (que envolve testar contra ~2852 poligonos) a cada request."""
    try:
        coords = _coords_all()
    except FileNotFoundError:
        return
    site_solos = models.get_all_site_solos()
    for site, (lat, lon) in coords.items():
        if site in site_solos:
            continue
        resultado = soil_service.tipo_solo_embrapa(lat, lon) or soilgrids_service.tipo_solo_soilgrids(lat, lon)
        models.set_site_solo(site, resultado)


def _auto_detectar_paises_novos():
    """Fazenda com coordenada mas ainda sem pais marcado (nem por escolha
    manual na aba Fazendas, nem por deteccao anterior) tem o pais
    detectado sozinho pela coordenada (contorno estatico do Chile, etc --
    ver `countries.detectar_pais_por_coordenada`), e a escolha e' GRAVADA
    mesmo quando da' Brasil (o padrao) -- assim essa fazenda fica marcada
    como "ja testada" e nunca mais entra nesse calculo de novo, so' se
    alguem trocar manualmente depois. So' faz o teste geometrico (o unico
    passo que custa alguma coisa, ~300KB de GeoJSON) pra quem realmente
    ainda nao foi testado -- em regime permanente (a maioria das fazendas
    ja' testada) isso e' so' duas consultas rapidas ao banco, sem abrir
    nenhum arquivo."""
    try:
        coords = _coords_all()
    except FileNotFoundError:
        return
    site_countries = models.get_all_site_countries()
    for site, (lat, lon) in coords.items():
        if site in site_countries:
            continue
        models.set_site_country(site, countries.detectar_pais_por_coordenada(lat, lon))


@app.route("/sw.js")
def service_worker():
    """Serve o service worker na RAIZ do site (nao em /static/sw.js) de
    proposito -- o escopo padrao de um service worker e' a pasta de onde
    ele foi servido, e a pagina de login (que ele precisa poder
    interceptar) vive na raiz."""
    return send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")


@app.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(_inicio_cliente() if current_user.is_cliente else _inicio_equipe())
    return redirect(url_for("login"))


def _inicio_equipe():
    """Depois do login o Master entra no Mapa Doencas (pedido do Alan, 04/12/2026); o resto da equipe no Mapa
    ou, sem acesso a ele (aba de Configuracoes), em Alertas."""
    if current_user.is_master:
        return url_for("mapa_1")
    return url_for("mapa") if pode_acessar_aba("mapa") else url_for("dashboard")


def _inicio_cliente():
    """Cliente entra direto no Site (1a aba do site que o plano libera);
    sem aba do site no plano, nas Culturas do app (pedido do Alan, 08/11/2026).
    Sem acesso (prazo vencido sem pagamento): direto na Assinatura."""
    if not _acesso_cliente()[1]:
        return url_for("cliente_assinatura")
    abas = _abas_site_do_cliente()
    for recurso, _rotulo, endpoint in ABAS_SITE_MENU:
        if recurso in abas:
            return url_for(endpoint)
    return url_for("cliente_home")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        # Marcado por padrao (checkbox comeca "checked" no HTML) -- so
        # fica de fora do POST se a pessoa desmarcar antes de entrar,
        # pedido explicito do usuario pra nao precisar digitar login e
        # senha toda vez. Cookie separado do Flask-Login (assinado com
        # o mesmo secret_key persistido em disco -- ver
        # _load_or_create_secret_key -- entao sobrevive a redeploy),
        # dura 365 dias por padrao (REMEMBER_COOKIE_DURATION).
        lembrar = bool(request.form.get("remember"))
        row = models.get_user_by_username(username)
        if row and check_password_hash(row["password_hash"], password):
            login_user(User(row), remember=lembrar)
            return redirect(url_for("index") if row["is_cliente"] else _inicio_equipe())
        if row and row["temp_password_hash"] and _senha_temporaria_valida(row) \
                and check_password_hash(row["temp_password_hash"], password):
            # Senha de "esqueci a senha" -- uso unico, apaga na hora (nao
            # da' pra logar de novo com ela) e forca definir uma senha
            # definitiva antes de liberar o resto do app (ver
            # _forcar_definir_senha, o before_request logo abaixo).
            models.clear_user_temp_password(row["id"])
            login_user(User(row), remember=lembrar)
            session["deve_definir_senha"] = True
            return redirect(url_for("definir_nova_senha"))
        flash("Usuário ou senha inválidos.", "error")
    return render_template("login.html", google_login=google_drive.configurado())


def _google_login_redirect_uri():
    return url_for("login_google_retorno", _external=True,
                   _scheme="http" if request.host.split(":")[0] in ("127.0.0.1", "localhost") else "https")


@app.route("/login/google")
def login_google():
    """"Entrar com Google" (pedido do Alan, 26/11/2026): o mesmo cliente OAuth do Google Drive. So' entra quem ja'
    tem conta com o mesmo e-mail -- nao cria conta (o cadastro tem as etapas dele)."""
    if not google_drive.configurado():
        flash("Entrar com Google ainda não está disponível.", "error")
        return redirect(url_for("login"))
    session["google_login_state"] = secrets.token_urlsafe(24)
    # Botao do "Criar conta" manda o "Você é" ja' escolhido (pedido do Alan, 26/11/2026): volta marcado.
    perfil = request.args.get("perfil", "")
    if perfil in PERFIS_CADASTRO:
        session["google_perfil"] = perfil
    else:
        session.pop("google_perfil", None)
    return redirect(google_drive.url_login(_google_login_redirect_uri(), session["google_login_state"]))


@app.route("/login/google/retorno")
def login_google_retorno():
    state = session.pop("google_login_state", None)
    if request.args.get("error") or not state or request.args.get("state") != state or not request.args.get("code"):
        flash("Não foi possível entrar com o Google -- tente de novo.", "error")
        return redirect(url_for("login"))
    try:
        dados = google_drive.dados_do_login(request.args["code"], _google_login_redirect_uri())
    except google_drive.ErroDrive as e:
        flash(f"Não foi possível entrar com o Google: {e}", "error")
        return redirect(url_for("login"))
    email = (dados.get("email") or "").strip()
    if not email or not dados.get("email_verified"):
        flash("A conta Google não tem um e-mail confirmado.", "error")
        return redirect(url_for("login"))
    contas = models.usuarios_por_email(email)
    if not contas:
        # Conta nova com o Google (pedido do Alan, 26/11/2026): vai pro "Criar conta" com nome e e-mail ja'
        # preenchidos e sem senha; depois entra sempre com o Google.
        session["google_cadastro"] = {"email": email, "nome": " ".join((dados.get("name") or "").split())[:80],
                                      "perfil": session.pop("google_perfil", "")}
        flash(f"Ainda não há conta com {email}. Complete o cadastro -- você vai entrar com o Google, sem senha.", "success")
        return redirect(url_for("solicitar_acesso"))
    if len(contas) > 1:
        flash(f"Mais de uma conta usa o e-mail {email} -- entre com usuário e senha.", "error")
        return redirect(url_for("login"))
    row = contas[0]
    login_user(User(row), remember=True)
    return redirect(url_for("index") if row["is_cliente"] else _inicio_equipe())


def _senha_temporaria_valida(row):
    if not row["temp_password_expires_at"]:
        return False
    return datetime.now() < datetime.fromisoformat(row["temp_password_expires_at"])


def _gerar_senha_temporaria(tamanho=8):
    # Sem 0/O, 1/l/I -- caracteres que se confundem facil lendo no
    # celular (a senha e' recebida por WhatsApp, digitada de cabeca).
    alfabeto = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alfabeto) for _ in range(tamanho))


def _contato_confere(row, contato):
    """E-mail (sem diferenciar maiusculas) ou celular (mesmos digitos ou os 11 ultimos) do cadastro."""
    if "@" in contato:
        return (row["email"] or "").strip().lower() == contato.lower()
    digitos, do_cadastro = re.sub(r"\D", "", contato), re.sub(r"\D", "", row["telefone"] or "")
    return len(digitos) >= 10 and bool(do_cadastro) and (digitos == do_cadastro or digitos[-11:] == do_cadastro[-11:])


def _mascarar_email(email):
    nome, _, dominio = email.partition("@")
    return (nome[:2] + "***@" + dominio) if dominio else email


def _mascarar_celular(numero):
    d = re.sub(r"\D", "", numero)
    return f"o celular terminado em {d[-4:]}" if len(d) >= 4 else "o celular informado"


def _email_em_segundo_plano(funcao):
    threading.Thread(target=funcao, daemon=True).start()


_LOG_RECUPERACAO = "recuperacao_senha_log"


def _registrar_recuperacao(usuario, canal, resultado):
    """Ultimos pedidos do "Esqueci minha senha" pra tela Recuperação de senha (Master) -- nunca guarda a senha."""
    try:
        log = json.loads(models.get_setting(_LOG_RECUPERACAO) or "[]")
    except ValueError:
        log = []
    log.insert(0, {"em": models._agora_cuiaba(), "usuario": usuario[:60], "canal": canal, "resultado": resultado[:200]})
    models.set_setting(_LOG_RECUPERACAO, json.dumps(log[:20], ensure_ascii=False))


@app.route("/esqueci-senha", methods=["GET", "POST"])
def esqueci_senha():
    # Senha temporaria (pedidos do Alan, 26/11/2026): usuario + e-mail OU celular do cadastro. Vai pelo canal DIGITADO:
    # e-mail -> e-mail; celular -> WhatsApp (falhou = e-mail do cadastro, se houver).
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        contato = request.form.get("contato", request.form.get("email", "")).strip()
        pelo_email = "@" in contato
        canal = "e-mail" if pelo_email else "WhatsApp"
        chave = username.lower()
        agora = datetime.now()
        ultima = _esqueci_senha_ultima_solicitacao.get(chave)
        em_cooldown = ultima and (agora - ultima).total_seconds() < ESQUECI_SENHA_COOLDOWN_SEGUNDOS
        row = (models.get_user_by_username(username) or models.usuario_sem_maiusculas(username)) if contato else None
        # Avisa na hora o que esta' errado (pedido do Alan, 26/11/2026): a pessoa nao fica esperando um envio que
        # nunca vai chegar. (Antes a resposta era sempre igual, pra nao revelar se o usuario existe.)
        erro = None
        if not row:
            _registrar_recuperacao(username, canal, "usuário não encontrado")
            erro = "Usuário não encontrado. Confira como ele foi digitado no cadastro."
        elif not _contato_confere(row, contato):
            _registrar_recuperacao(username, canal, f"o {canal} digitado não é o do cadastro")
            erro = (f"O {'e-mail' if pelo_email else 'celular'} digitado não é o do cadastro deste usuário. "
                    f"Confira e tente de novo{'' if pelo_email else ' (DDD + número)'}.")
        elif em_cooldown:
            _registrar_recuperacao(username, canal, "pedido repetido em menos de 5 minutos -- não reenviado")
            espera = max(1, int((ESQUECI_SENHA_COOLDOWN_SEGUNDOS - (agora - ultima).total_seconds()) // 60) + 1)
            erro = (f"Já enviamos uma senha temporária há poucos minutos -- confira o {canal}"
                    f"{' (e a caixa de spam)' if pelo_email else ''}. Para pedir outra, aguarde {espera} minuto(s).")
        if erro:
            flash(erro, "error")
            return render_template("esqueci_senha.html", google_login=google_drive.configurado(),
                                   username=username, contato=contato)
        else:
            _esqueci_senha_ultima_solicitacao[chave] = agora
            senha_temporaria = _gerar_senha_temporaria()
            models.set_user_temp_password(row["id"], senha_temporaria, SENHA_TEMPORARIA_VALIDADE_MINUTOS)
            texto = (
                f"OneAgro App: recebemos um pedido para redefinir a sua senha.\n\n"
                f"Usuário: {row['username']}\n"
                f"Senha temporária: {senha_temporaria}\n\n"
                f"Ela vale por {SENHA_TEMPORARIA_VALIDADE_MINUTOS} minutos e só funciona uma vez -- assim que "
                f"você entrar com ela ({url_for('login', _external=True)}), o sistema vai pedir para criar uma "
                f"senha nova.\n\n"
                f"Se você não pediu isso, pode ignorar esta mensagem -- sua senha continua a mesma."
            )
            telefone = (row["telefone"] or "").strip()
            para_email = (row["email"] or "").strip()
            usuario = row["username"]

            def _enviar():
                with app.app_context():
                    ok, msg, por = False, "sem celular nem e-mail", canal
                    if not pelo_email and telefone:
                        ok, msg = whatsapp.send_whatsapp(telefone, texto)
                    if not ok and para_email:
                        por = "e-mail"
                        ok, msg = email_envio.enviar(para_email, "OneAgro App - senha temporária", texto + "\n\nOneAgro")
                    _registrar_recuperacao(usuario, por, f"enviado para {para_email if por == 'e-mail' else telefone}"
                                           if ok else f"falha: {msg}")
            _email_em_segundo_plano(_enviar)
        # Mensagem conforme o canal (pedido do Alan, 27/11/2026).
        if pelo_email:
            flash(f"Pronto! Enviamos a senha temporária por e-mail para {_mascarar_email(contato)}. Ela vale por "
                  f"{SENHA_TEMPORARIA_VALIDADE_MINUTOS} minutos -- confira também a caixa de spam.", "success")
        else:
            flash(f"Pronto! Enviamos a senha temporária pelo WhatsApp para {_mascarar_celular(contato)}. Ela vale por "
                  f"{SENHA_TEMPORARIA_VALIDADE_MINUTOS} minutos.", "success")
        return redirect(url_for("login"))
    return render_template("esqueci_senha.html", google_login=google_drive.configurado())


@app.before_request
def _forcar_definir_senha():
    # Quem logou com a senha temporaria de "esqueci a senha" precisa
    # definir uma senha definitiva antes de usar o resto do app -- estado
    # guardado na SESSION (nao no banco) de proposito: se o usuario fechar
    # o navegador antes de trocar, na proxima vez ele so' pede "esqueci a
    # senha" de novo e recomeca limpo, sem "flag" nenhuma grudada no banco.
    if current_user.is_authenticated and session.get("deve_definir_senha") \
            and request.endpoint not in ("definir_nova_senha", "logout", "static"):
        return redirect(url_for("definir_nova_senha"))


@app.route("/definir-nova-senha", methods=["GET", "POST"])
@login_required
def definir_nova_senha():
    if not session.get("deve_definir_senha"):
        return redirect(_inicio_equipe())
    if request.method == "POST":
        nova = request.form.get("senha_nova", "")
        confirmar = request.form.get("senha_confirmar", "")
        if not nova or len(nova) < 6:
            flash("A nova senha precisa ter pelo menos 6 caracteres.", "error")
        elif nova != confirmar:
            flash("A confirmação não bate com a nova senha.", "error")
        else:
            models.set_user_password(int(current_user.id), nova)
            session.pop("deve_definir_senha", None)
            flash("Senha definida com sucesso.", "success")
            return redirect(_inicio_equipe())
    return render_template("definir_nova_senha.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


def _estado_busca():
    with _fetch_lock:
        return {"rodando": _fetch_state["running"], "pct": _fetch_state.get("pct")}


@app.template_global()
def estado_atualizacao(qual):
    """{"rodando", "pct"} de cada "Atualizar" do site (pedido do Alan, 11/11/2026):
    busca do BioScout, base do Agrofit e mapas de cobertura da Anatel."""
    if qual == "bioscout":
        return _estado_busca()
    if qual == "agrofit":
        st = agrofit_dados.status()
        p = st.get("progresso") or {}
        pct = None
        if st["baixando"]:
            if p.get("etapa") == "baixando" and p.get("total"):
                pct = 5 + int(75 * p.get("baixados", 0) / p["total"])
            elif p.get("etapa") == "processando":
                pct = 85
            else:
                pct = 2
        return {"rodando": st["baixando"], "pct": pct}
    if qual == "fito":
        return fito_proc.estado()
    if qual == "anatel":
        info = sinal_celular.info()
        p = info.get("progresso") or {}
        pct = int(100 * p.get("feitos", 0) / p["total"]) if info["rodando"] and p.get("total") else None
        return {"rodando": info["rodando"], "pct": pct}
    return {"rodando": False, "pct": None}


@app.route("/atualizacao/<qual>/status")
@login_required
def atualizacao_status(qual):
    if qual not in ("bioscout", "agrofit", "anatel", "fito"):
        abort(404)
    return jsonify(estado_atualizacao(qual))


@app.route("/dashboard/atualizar", methods=["POST"])
@login_required
def dashboard_atualizar():
    """Botao 'Forcar atualizacao' do Painel -- pede uma busca nova sem
    esperar os dados ficarem velhos (os 15 min do `_maybe_auto_refresh`).
    Funciona tanto local (script PowerShell) quanto no site hospedado
    (BIOSCOUT_USERNAME/BIOSCOUT_PASSWORD, busca em Python -- ver
    `bioscout_fetch.py`); sem nenhum dos dois configurados, avisa em vez
    de fingir que funcionou."""
    if not _fetch_configured() and request.headers.get("X-Progresso") == "1":
        return jsonify(ok=False, erro="Nenhuma busca de dados configurada nesse ambiente -- avise um administrador.")
    if not _fetch_configured():
        flash(
            "Nenhuma busca de dados configurada nesse ambiente (nem "
            "BIOSCOUT_USERNAME/BIOSCOUT_PASSWORD, nem o script local) -- avise "
            "um administrador.",
            "error",
        )
    elif request.headers.get("X-Progresso") == "1":
        # Botao "Atualizando... XX%" (pedido do Alan, 11/11/2026): sem aviso no topo.
        _start_fetch_if_not_running()
        return jsonify(ok=True)
    elif _start_fetch_if_not_running():
        flash(
            "Busca de dados nova comecou em segundo plano. Atualize a pagina "
            "daqui a pouco para ver os dados mais recentes.",
            "success",
        )
    else:
        flash("Já tem uma busca de dados em andamento -- aguarde ela terminar.", "success")
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/dashboard")
@login_required
def dashboard():
    _maybe_auto_refresh()  # silencioso -- nao avisa mais no topo da pagina, so acontece
    if current_user.is_admin:
        permitted = _sites_ativos_para_admin()  # admin ve todas as fazendas ativas
    else:
        permitted = set(models.get_user_permitted_site_names(int(current_user.id)))
        if not permitted:
            return render_template("dashboard.html", cards_by_site={}, no_access=True)
    # Doenca que so' vale em alguns estados (Oidio/Alternaria) sai daqui tambem (pedido do Alan, 14/11/2026).
    cards_lidos = _cards_by_site_all(permitted, _load_translations())
    cards_by_site = _filtrar_por_estado(cards_lidos)
    # Painel mostra TODAS as caixas de doenca sempre -- o filtro de cultura
    # so se aplica nas abas Recomendacoes (Safra / 2 Safra), nao aqui.
    # Umidade/chuva vem SEMPRE da Open-Meteo (mesma fonte usada em
    # Recomendacoes/Alertas Clima/WhatsApp) -- nao mais do clima que o
    # BioScout mandava por device (modelo, nao sensor), que so' ficava tao fresco quanto a
    # ultima sincronizacao daquele aparelho (podendo ficar velho bem na
    # hora que a fazenda mais precisa de clima confiavel, ver
    # DADOS_BLOQUEIO_DIAS) -- pedido explicito do usuario ("sempre
    # atualizar a informacao de clima"). Mostrado uma vez so, ao lado do
    # nome da fazenda, em vez de repetir em cada caixa de doenca.
    weather_by_site = {}
    dados_status_by_site = {}
    nomes_virtuais = {vf["site_name"]: vf["nome"] for vf in models.get_all_virtual_farms()}
    coords = _weather_coords_all()
    mais_recente_by_site = {site: max(cards, key=lambda c: c["data"]) for site, cards in cards_lidos.items() if cards}
    _prefetch_weather(list(cards_by_site.keys()), coords)
    for site in cards_by_site:
        cards = cards_lidos[site]  # data/dias sem leitura pelas leituras todas, mesmo as que nao aparecem
        mais_recente = mais_recente_by_site[site]
        weather = _get_weather_for_site(site, coords)
        weather_by_site[site] = {
            "umidade": weather.get("umidade_atual") if weather else None,
            "chuva": weather.get("chuva_atual_mm") if weather else None,
            "chuva_24h": weather.get("chuva_24h_mm") if weather else None,
            "data": mais_recente["data"],
        }
        dias_sem_leitura = _dias_sem_leitura(cards)
        dados_status_by_site[site] = {
            "dias_sem_leitura": dias_sem_leitura,
            "nivel_dados": _nivel_dados_site(site, cards),
            "virtual": site in nomes_virtuais,
            "nome_exibicao": _nome_exibicao(site),
        }

    # Mesma ordem de todas as telas (`_ordem_fazenda`): pais (Brasil
    # primeiro), nome, tempo sem sinal.
    sites_ordenados = sorted(cards_by_site, key=lambda s: (_ordem_fazenda(s), dados_status_by_site[s]["dias_sem_leitura"] or 0))
    cards_by_site = {s: cards_by_site[s] for s in sites_ordenados}

    return render_template(
        "dashboard.html", cards_by_site=cards_by_site, no_access=False,
        weather_by_site=weather_by_site, dados_status_by_site=dados_status_by_site,
        fetch_last_error=_fetch_state["last_error"] if current_user.is_admin else None,
        # Fazenda que o BioScout nao libera (403): aviso a parte; oculta = nao avisa (pedido do Alan, 14/11/2026).
        fetch_sem_permissao=[_nome_exibicao(n) for n in _fetch_state.get("sem_permissao") or []
                             if n not in models.get_deactivated_site_names()] if current_user.is_admin else [],
    )


def _uf_por_site():
    """site_name -> UF/regiao (sigla do estado, ou nome da regiao pra
    fazenda de outro pais), pela estacao oficial mais proxima da
    coordenada da fazenda -- INMET pro Brasil, DMC pro Chile (ver
    `countries.py`; cada fazenda usa o pais marcado na aba Fazendas,
    `models.get_all_site_countries`, default 'BR'). Usado pro filtro de
    estado/regiao na aba Graficos. Inclui fazenda real
    (`data_reader.read_site_coordinates`, direto do CSV, sem cache -- uma
    fazenda cadastrada agora ja aparece no proximo carregamento da
    pagina) e fazenda virtual/estimada (`models.get_all_virtual_farms`,
    ver `_graficos_dados` pra como a serie dela e' interpolada das
    fazendas reais na vizinhanca). NAO precisa de cache proprio aqui -- o
    catalogo de estacoes de cada provedor (a parte cara disso, um fetch
    de rede) ja tem seu proprio cache de 24h; com ele pronto, calcular a
    UF/regiao de cada fazenda e' so' um haversine contra uma lista ja em
    memoria (barato mesmo pra' dezenas de fazendas). Fazenda sem
    coordenada, ou sem estacao proxima resolvida (catalogo fora do ar, ou
    sem credencial configurada pro provedor daquele pais), fica com UF
    None -- nunca quebra a pagina por causa disso, so' nao aparece nos
    filtros de estado. Ponto "so clima" (tipo='clima', aba Alertas Clima)
    fica de fora -- nao tem doenca nenhuma pra mostrar em grafico, pedido
    explicito do usuario."""
    coords = _coords_all()
    site_countries = models.get_all_site_countries()
    virtual_clima_names = {vf["site_name"] for vf in models.get_all_virtual_farms() if vf.get("tipo") == "clima"}
    por_site = {}
    for site, latlon in coords.items():
        if site in virtual_clima_names:
            continue
        provider = countries.get_country(site_countries.get(site, countries.DEFAULT_COUNTRY))["station_provider"]
        estacao = provider.estacao_mais_proxima(*latlon)
        por_site[site] = estacao["uf"] if estacao else None
    return por_site


def _hoje_cuiaba():
    return (datetime.now(timezone.utc) - timedelta(hours=4)).date()


def _agora_cuiaba_dt():
    """Como `_hoje_cuiaba()`, so' que devolve o datetime completo (nao so'
    a data) -- usado onde precisa somar/comparar horario, nao so' dia.
    Mesma formula de `models._agora_cuiaba()` (que devolve string): tem
    que ser SEMPRE essa, nunca `datetime.now()` puro, porque o container
    roda em UTC (sem `TZ` no Dockerfile) e qualquer horario gravado com
    `datetime.now()` fica ~4h fora ao ser comparado com algo gravado via
    `_agora_cuiaba()`."""
    return datetime.now(timezone.utc) - timedelta(hours=4)


def _sites_permitidos_usuario():
    """Todas as fazendas ATIVAS se admin (`_sites_ativos_para_admin`);
    senao o conjunto de fazendas liberadas pra esse usuario (mesmo
    `get_user_permitted_site_names` ja usado no Painel/Mapa/Manejo) --
    usado pra aba Graficos nunca mostrar dado de fazenda que o usuario
    nao tem permissao de ver, nem fazenda desativada."""
    if current_user.is_admin:
        return _sites_ativos_para_admin()
    return set(models.get_user_permitted_site_names(int(current_user.id)))


def _parse_iso_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_data_anotacao(texto):
    """O campo "Data/Anotacao" da aba Anotacoes de Safra (TS/Sulco/Folha)
    e "Data plantio" (Dados de Plantio) sao texto livre, nao um
    `<input type=date>` -- tenta 'DD/MM/AAAA', 'DD/MM/AA' e 'DD/MM'
    nessa ordem. Com ano, devolve a data ISO exata (`data_iso`); so' dia/
    mes (sem ano), devolve `dia_mes` ("DD/MM") pra' quem usa casar contra
    QUALQUER ano do periodo mostrado no grafico (ver `graficos.html`,
    onde pode ter ambiguidade se o periodo passar de 1 ano -- mostra a
    marca em todo ano que bater). None quando o texto nao bate com
    nenhum formato (anotacao solta tipo "meados de marco" e' so'
    ignorada, sem quebrar o grafico)."""
    texto = (texto or "").strip()
    if not texto:
        return None
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return {"data_iso": datetime.strptime(texto, fmt).date().isoformat(), "dia_mes": None}
        except ValueError:
            continue
    try:
        dt = datetime.strptime(texto, "%d/%m")
        return {"data_iso": None, "dia_mes": f"{dt.day:02d}/{dt.month:02d}"}
    except ValueError:
        return None


def _farm_anotacoes(site, produtos_by_site, plantio_by_site):
    """Lista de {"data_iso"|"dia_mes", "tipo"} (`tipo` = 'ts'/'sulco'/
    'folha'/'plantio') pra marcar no grafico de Esporos e de Risco de
    Infeccao (aba Graficos, `montarGraficoEsporos`/`montarGraficoRisco`
    em graficos.html) -- reune TS/Sulco/Folha (aba Anotacoes de Safra) e
    Plantio (Dados de Plantio) de TODAS as safras dessa fazenda (o
    grafico pode olhar qualquer periodo, nao so' uma safra). Deduplicado
    por (data, tipo) -- uma fazenda com quimico E biologico no mesmo dia
    do mesmo momento vira UMA marca so', nao duas sobrepostas."""
    vistos = set()
    resultado = []
    for (safra, momento, tipo), linhas in produtos_by_site.get(site, {}).items():
        for linha in linhas:
            parsed = _parse_data_anotacao(linha.get("data_anotacao"))
            if not parsed:
                continue
            chave = (parsed["data_iso"] or parsed["dia_mes"], momento)
            if chave in vistos:
                continue
            vistos.add(chave)
            resultado.append({**parsed, "tipo": momento})
    for safra, linhas in plantio_by_site.get(site, {}).items():
        for linha in linhas:
            parsed = _parse_data_anotacao(linha.get("data_plantio"))
            if not parsed:
                continue
            chave = (parsed["data_iso"] or parsed["dia_mes"], "plantio")
            if chave in vistos:
                continue
            vistos.add(chave)
            resultado.append({**parsed, "tipo": "plantio"})
    return resultado


@app.route("/graficos")
@login_required
def graficos():
    fim = _hoje_cuiaba()
    inicio = fim - timedelta(days=14)
    permitidos = _sites_permitidos_usuario()
    uf_por_site = _uf_por_site()
    if permitidos is not None:
        uf_por_site = {s: uf for s, uf in uf_por_site.items() if s in permitidos}
    site_countries = models.get_all_site_countries()
    estacoes_disponiveis = sorted(uf_por_site.keys(), key=_ordem_fazenda)
    # Pais (nao mais Estado -- generaliza melhor com fazenda fora do
    # Brasil, onde "Estado" nao faz sentido/nao existe): mesmo pais
    # registrado da fazenda (aba Fazendas) que ja decide qual provedor de
    # estacao `_uf_por_site` usa pra achar a UF/regiao, entao filtrar por
    # ele continua 100% consistente com o filtro de Estacao.
    paises_presentes = sorted(
        {site_countries.get(s, countries.DEFAULT_COUNTRY) for s in uf_por_site},
        key=lambda c: countries.get_country(c)["nome"],
    )
    # Filtro de Cultura -- so' as culturas escolhidas em alguma safra nas
    # abas Recomendacoes (seletor "Cultura atual" de cada fazenda), das
    # fazendas que o usuario enxerga.
    culturas_em_uso = sorted({
        v["cultura"] for (site, _), v in models.get_all_farm_culturas().items()
        if v["cultura"] and v["cultura"] != CULTURA_TODOS and site in uf_por_site
    }, key=str.lower)
    estacoes_info = [
        {
            "nome": s, "nome_exibicao": _nome_exibicao(s), "uf": uf_por_site.get(s),
            "pais": site_countries.get(s, countries.DEFAULT_COUNTRY),
            "plano": _plano_da_fazenda(s)["nome"] or "Sem plano",
        }
        for s in estacoes_disponiveis
    ]
    return render_template(
        "graficos.html", inicio=inicio.isoformat(), fim=fim.isoformat(),
        culturas_disponiveis=culturas_em_uso,
        estacoes_disponiveis=estacoes_info,
        # Filtro de planos (pedido do Alan, 09/11/2026), na ordem de Planos e Valores.
        planos_disponiveis=[n for n in [p["nome"] for p in models.get_planos()] + ["Sem plano"]
                            if any(e["plano"] == n for e in estacoes_info)],
        paises_disponiveis=[{"code": c, "nome": countries.get_country(c)["nome"]} for c in paises_presentes],
    )


@app.route("/graficos/dados")
@login_required
def graficos_dados():
    """JSON consumido pelo JS da aba Graficos -- um grafico por doenca
    (lista dinamica, vem do que ja apareceu no BioScout, ver
    `data_reader.read_unique_display_names`), cada um com uma serie de
    esporos (preta) e uma de risco de germinacao 0-100% (azul) por
    estacao visivel. A curva de esporos e' capada no `maximo` cadastrado
    da doenca -- quando o valor real passa disso, o ponto fica marcado
    em `excedido` (seta vermelha no grafico) em vez de deixar a linha
    disparar acima do teto."""
    fim = _parse_iso_date(request.args.get("fim")) or _hoje_cuiaba()
    inicio = _parse_iso_date(request.args.get("inicio")) or (fim - timedelta(days=14))
    if inicio > fim:
        inicio, fim = fim, inicio

    permitidos = _sites_permitidos_usuario()
    uf_por_site = _uf_por_site()
    if permitidos is not None:
        uf_por_site = {s: uf for s, uf in uf_por_site.items() if s in permitidos}
    todos_sites = sorted(uf_por_site.keys(), key=_ordem_fazenda)
    site_countries = models.get_all_site_countries()

    estacoes_sel = [s for s in request.args.getlist("estacao") if s]
    paises_sel = [p for p in request.args.getlist("pais") if p]
    if estacoes_sel:
        sites = [s for s in todos_sites if s in estacoes_sel]
    elif paises_sel:
        sites = [s for s in todos_sites if site_countries.get(s, countries.DEFAULT_COUNTRY) in paises_sel]
    else:
        # Sem filtro escolhido -- mostra tudo. Antes tinha um default
        # fixo pro estado "MT" (Mato Grosso), mas com fazendas em mais de
        # um pais nao ha' mais um estado/regiao obviamente "principal" pra
        # supor sozinho.
        sites = todos_sites
    # So restringe as doencas mostradas ao que a(s) estacao(oes)
    # selecionada(s) realmente tem cadastrado quando o filtro bateu com
    # alguma fazenda de verdade -- ver `filtro_estacao_aplicado` mais
    # abaixo (usa `spore_lookup`/vizinhas, calculado depois de `sites`).
    cultura_sel = (request.args.get("cultura") or "").strip()
    if cultura_sel:
        # Mesma regra das abas Recomendacoes: fazenda com essa cultura em
        # alguma safra (Safra/2a/3a); doencas pela matriz Doencas x
        # Culturas (`_filter_cards_by_cultura`) -- doenca sem marcacao
        # nenhuma na matriz nunca e' escondida.
        culturas_by_site = models.get_all_farm_culturas()
        sites = [
            s for s in sites
            if any(culturas_by_site.get((s, safra), {}).get("cultura") == cultura_sel for safra, _ in models.SAFRAS)
        ]
        if not sites:
            return jsonify({
                "inicio": inicio.isoformat(), "fim": fim.isoformat(), "dias": [],
                "doencas": [], "rosa_ventos": {}, "num_dias_previsao": 0, "anotacoes": {},
            })
    filtro_estacao_aplicado = bool(estacoes_sel) and bool(sites)
    if not sites:
        # Filtro nao bateu com nenhuma fazenda (ex.: catalogo de estacoes
        # fora do ar na primeira chamada, ou filtro de pais sem
        # fazenda cadastrada) -- mostra tudo em vez de pagina vazia.
        sites = todos_sites

    dias = []
    d = inicio
    while d <= fim:
        dias.append(d.isoformat())
        d += timedelta(days=1)

    # Risco de infeccao previsto pros proximos 5 dias -- so' quando o
    # filtro esta olhando "ate' agora" (senao nao faz sentido colar
    # previsao do tempo real numa janela historica antiga). Reusa a
    # mesma chamada de Open-Meteo que a aba Manejo/PDF ja faz por
    # fazenda (com cache, `_get_weather_for_site`) -- forecast_days=6 ja'
    # vem na resposta, so' nao era guardado antes (ver
    # `weather_forecast.get_weather_forecast`).
    hoje = _hoje_cuiaba()
    dias_previsao = []
    if fim >= hoje - timedelta(days=2):
        dias_previsao = [d for d in (
            (hoje + timedelta(days=i)).isoformat() for i in range(1, 6)
        ) if d not in dias]
    dias_previsao_set = set(dias_previsao)
    dias = dias + dias_previsao

    # `_weather_coords_all()` (nao `_coords_all()`) -- a previsao horaria
    # daqui precisa respeitar a estacao escolhida em
    # `weather_station_overrides` igual toda outra tela (Painel,
    # Recomendacoes, WhatsApp, PDF), senao o `_weather_cache` compartilhado
    # fica com o clima calculado na coordenada ERRADA (a propria fazenda,
    # nao a estacao) -- bug real ja visto em producao (fazenda com estacao
    # escolhida na aba Fazendas nao refletia isso no relatorio, porque
    # essa rota "envenenava" o cache primeiro com a coordenada errada).
    coords_all = _weather_coords_all()
    previsao_horaria_por_site = {}
    if dias_previsao:
        _prefetch_weather(sites, coords_all)
    for site in sites:
        if not dias_previsao:
            break
        clima = _get_weather_for_site(site, coords_all)
        previsao_horaria_por_site[site] = (clima or {}).get("previsao_horaria_por_dia", {})

    translations = models.get_all_disease_translations()
    spore_lookup = data_reader.build_disease_concentration_lookup(data_reader.read_spore_counts())
    # Clima so' de fonte externa (pedido do usuario): do BioScout, so'
    # esporos -- `_completar_clima_horario` mais abaixo preenche tudo.
    hourly_lookup = {}
    device_by_site = data_reader.read_site_device_ids()

    def _horas_do_dia(site, dia_iso):
        if dia_iso in dias_previsao_set:
            return previsao_horaria_por_site.get(site, {}).get(dia_iso)
        return hourly_lookup.get((device_by_site.get(site), dia_iso))

    # Fazenda virtual/estimada nao tem leitura de esporo nem estacao
    # propria -- os dias HISTORICOS de esporos/risco/vento dela vem do
    # mesmo IDW (Inverse Distance Weighting) usado no Mapa Interpolado,
    # dia a dia, a partir das fazendas reais dentro do raio dela (sempre
    # as mesmas, independente do filtro Estado/Estacao da pagina --
    # `estacoes_no_raio` usa `coords_reais_todas`, nao `sites`). Os dias
    # de PREVISAO continuam vindo da previsao de verdade na coordenada
    # do proprio ponto (`_horas_do_dia` acima, ja funciona pra fazenda
    # virtual desde que ela tenha coordenada -- ver `_get_weather_for_site`).
    coords_reais_todas = data_reader.read_site_coordinates()
    vizinhas_por_ponto_virtual = {
        vf["site_name"]: virtual_farms.estacoes_no_raio(vf["lat"], vf["lon"], vf["raio_km"], coords_reais_todas)
        for vf in models.get_all_virtual_farms()
        if vf["site_name"] in sites
    }
    sites_reais_clima = set(sites) | {real for vizinhas in vizinhas_por_ponto_virtual.values() for real, _ in vizinhas}
    hourly_lookup = _completar_clima_horario(
        hourly_lookup, device_by_site, sites_reais_clima, [d for d in dias if d not in dias_previsao_set]
    )

    # Mesma ordem (nome cientifico) ja usada na aba Doencas -- os graficos
    # aparecem na mesma hierarquia, em vez da ordem crua de
    # `read_unique_display_names` (aparicao no CSV/BioScout). Pedido
    # explicito do usuario.
    doencas_en = sorted(
        data_reader.read_unique_display_names(),
        key=lambda en: _chave_alfabetica(translations.get(en, {}).get("nome_cientifico") or ""),
    )
    if cultura_sel:
        doenca_culturas = models.get_doenca_culturas()
        doencas_en = [en for en in doencas_en if not doenca_culturas.get(en) or cultura_sel in doenca_culturas[en]]
    if filtro_estacao_aplicado:
        # So' traz doenca realmente cadastrada na(s) estacao(oes)
        # selecionada(s) -- antes mostrava TODA doenca ja vista em
        # qualquer fazenda, inclusive as de cultura completamente
        # diferente da fazenda escolhida (ex.: doenca de uva aparecendo,
        # em branco, pro grafico de uma fazenda de soja). Pedido explicito
        # do usuario. Fazenda virtual/estimada usa a doenca das vizinhas
        # reais que alimentam sua interpolacao (`vizinhas_por_ponto_virtual`),
        # ja' que ela nunca tem leitura propria.
        doencas_por_site = {}
        for s, doenca in spore_lookup:
            doencas_por_site.setdefault(s, set()).add(doenca)
        doencas_das_estacoes = set()
        for site in sites:
            fontes = [real for real, _ in vizinhas_por_ponto_virtual[site]] if site in vizinhas_por_ponto_virtual else [site]
            for fonte in fontes:
                doencas_das_estacoes |= doencas_por_site.get(fonte, set())
        doencas_en = [en for en in doencas_en if en in doencas_das_estacoes]
    elif paises_sel:
        # Mesma hierarquia "Doenca x Pais" da aba Doencas (mirror de
        # "Doenca x Cultura"): doenca sem nenhum pais marcado nunca e'
        # escondida pelo filtro -- so' filtra quem ja foi classificado,
        # pra nao sumir um alerta novo/nao classificado por engano. A
        # matriz guarda o pais por NOME (texto livre, editavel -- ver
        # `models.set_paises_doenca_slots`), enquanto esse filtro vem por
        # CODIGO ISO (`countries.py`) -- converte pra nome antes de
        # cruzar; so' funciona pro pais cujo nome na matriz ainda bate
        # com o nome oficial (se alguem renomear o slot, esse pais para
        # de casar com o filtro ate' renomear de volta -- risco aceito,
        # o campo virou texto livre de proposito).
        doenca_paises = models.get_doenca_paises()
        nomes_sel = {countries.get_country(c)["nome"] for c in paises_sel}
        doencas_en = [
            en for en in doencas_en
            if not doenca_paises.get(en) or doenca_paises[en] & nomes_sel
        ]

    doencas_payload = []
    for doenca_en in doencas_en:
        info = translations.get(doenca_en, {})
        series = []
        risco_por_site, vento_por_site = {}, {}
        for site in sites:
            if site in vizinhas_por_ponto_virtual:
                vizinhas = vizinhas_por_ponto_virtual[site]

                historico_por_vizinha = {
                    real_site: {h["data"]: h for h in spore_lookup.get((real_site, doenca_en), [])}
                    for real_site, _ in vizinhas
                }
                esporos_interp = virtual_farms.interpolar_serie_diaria(
                    vizinhas, dias,
                    lambda real_site, dia_iso: (historico_por_vizinha.get(real_site, {}).get(dia_iso) or {}).get("concentracao"),
                )
                limites_modelo = {}
                for real_site, _ in vizinhas:
                    lista = spore_lookup.get((real_site, doenca_en), [])
                    if lista:
                        limites_modelo = {k: lista[-1].get(k) for k in ("warn", "danger", "maximo")}
                        break
                maximo_modelo = limites_modelo.get("maximo")

                esporos, excedido = [], []
                for v in esporos_interp:
                    if v is None:
                        esporos.append(None)
                        excedido.append(False)
                    elif maximo_modelo and v > maximo_modelo:
                        esporos.append(round(maximo_modelo, 1))
                        excedido.append(True)
                    else:
                        esporos.append(round(v, 1))
                        excedido.append(False)

                if not all(v is None for v in esporos):
                    series.append({
                        "estacao": site, "estacao_nome": _nome_exibicao(site), "esporos": esporos, "esporos_excedido": excedido,
                        "limite_warn": limites_modelo.get("warn"), "limite_danger": limites_modelo.get("danger"),
                        "limite_maximo": limites_modelo.get("maximo"),
                    })

                risco_idw = virtual_farms.interpolar_serie_diaria(
                    vizinhas, dias,
                    lambda real_site, dia_iso: calc_risco_diario_pct(
                        info, hourly_lookup.get((device_by_site.get(real_site), dia_iso))
                    ),
                )
                risco_do_ponto, vento_do_ponto = [], []
                for idx, dia_iso in enumerate(dias):
                    if dia_iso in dias_previsao_set:
                        risco_do_ponto.append(calc_risco_diario_pct(info, _horas_do_dia(site, dia_iso)))
                        vento_do_ponto.append(data_reader.vento_predominante_do_dia(_horas_do_dia(site, dia_iso)))
                        continue
                    risco_do_ponto.append(round(risco_idw[idx]) if risco_idw[idx] is not None else None)
                    # Direcao do vento nao da pra' interpolar por IDW
                    # numerico (e' categorica) -- media circular simples
                    # das vizinhas com dado naquele dia, mesmo espirito
                    # (sem peso por distancia) ja usado logo abaixo pra
                    # media entre fazendas selecionadas.
                    direcoes = [
                        d for d in (
                            data_reader.vento_predominante_do_dia(hourly_lookup.get((device_by_site.get(rs), dia_iso)))
                            for rs, _ in vizinhas
                        ) if d
                    ]
                    vento_do_ponto.append(data_reader.media_circular_direcoes(direcoes))
                risco_por_site[site] = risco_do_ponto
                vento_por_site[site] = vento_do_ponto
                continue

            historico_lista = spore_lookup.get((site, doenca_en), [])
            historico = {h["data"]: h for h in historico_lista}
            ultimo = historico_lista[-1] if historico_lista else {}
            esporos, excedido = [], []
            for dia_iso in dias:
                ponto = historico.get(dia_iso)
                if ponto is None or ponto["concentracao"] is None:
                    esporos.append(None)
                    excedido.append(False)
                    continue
                maximo, conc = ponto.get("maximo"), ponto["concentracao"]
                if maximo and conc > maximo:
                    esporos.append(round(maximo, 1))
                    excedido.append(True)
                else:
                    esporos.append(round(conc, 1))
                    excedido.append(False)

            if not all(v is None for v in esporos):
                series.append({
                    "estacao": site, "estacao_nome": _nome_exibicao(site), "esporos": esporos, "esporos_excedido": excedido,
                    "limite_warn": ultimo.get("warn"), "limite_danger": ultimo.get("danger"), "limite_maximo": ultimo.get("maximo"),
                })

            # Risco/vento calculados por TODAS as estacoes do filtro
            # (mesmo as sem leitura de esporo) -- viram uma unica serie
            # media logo abaixo, nunca uma por fazenda.
            risco_por_site[site] = [calc_risco_diario_pct(info, _horas_do_dia(site, d)) for d in dias]
            vento_por_site[site] = [
                data_reader.vento_predominante_do_dia(_horas_do_dia(site, d)) for d in dias
            ]

        # Media entre as fazendas selecionadas -- com 1 so' fazenda, e' a
        # media de 1 valor (ela mesma), entao o comportamento nao muda
        # nesse caso.
        risco_medio, vento_medio = [], []
        for idx in range(len(dias)):
            valores = [risco_por_site[s][idx] for s in sites if risco_por_site[s][idx] is not None]
            risco_medio.append(round(sum(valores) / len(valores)) if valores else None)
            direcoes = [vento_por_site[s][idx] for s in sites if vento_por_site[s][idx]]
            vento_medio.append(data_reader.media_circular_direcoes(direcoes))

        if series or any(v is not None for v in risco_medio):
            doencas_payload.append({
                "doenca_en": doenca_en,
                "doenca_pt": data_reader.get_doenca(doenca_en, translations),
                "series": series,
                "risco_pct": risco_medio,
                "vento_predominante": vento_medio,
            })
    # NAO reordena por doenca_pt aqui -- doencas_payload ja' sai na ordem
    # certa (hierarquia da aba Doencas, nome cientifico) porque foi
    # construido iterando `doencas_en` (ja' ordenado la em cima); um sort
    # por doenca_pt aqui reordenava tudo de novo, alfabetico por nome em
    # portugues, desfazendo a hierarquia -- bug que fazia os graficos
    # nao respeitarem a ordem da aba Doencas mesmo com `doencas_en`
    # ordenado certo.

    devices = [device_by_site.get(s) for s in sites if device_by_site.get(s)]
    vento_contagem = data_reader.contar_direcoes_vento(hourly_lookup, devices, dias)
    total_vento = sum(vento_contagem.values())
    rosa_ventos = {
        d: (round(c / total_vento * 100, 1) if total_vento else 0)
        for d, c in vento_contagem.items()
    }

    produtos_by_site = models.get_all_farm_produtos()
    plantio_by_site = models.get_all_farm_plantio()
    anotacoes = {}
    for site in sites:
        marcas = _farm_anotacoes(site, produtos_by_site, plantio_by_site)
        if marcas:
            anotacoes[site] = marcas

    return jsonify({
        "inicio": inicio.isoformat(), "fim": fim.isoformat(), "dias": dias,
        "doencas": doencas_payload, "rosa_ventos": rosa_ventos,
        "num_dias_previsao": len(dias_previsao), "anotacoes": anotacoes,
    })


def _country_map_context():
    """Variaveis compartilhadas por /mapa e /mapa-interpolado pra desenhar
    fronteira/grade de nuvens dos paises alem do Brasil -- ver
    templates/mapa.html e mapa_interpolado.html (mesmo mecanismo
    duplicado nos dois, como o resto da logica de fronteira ja era)."""
    country_boundary_urls = {}
    for code, info in countries.COUNTRIES.items():
        if info.get("boundary_mode") != "static_geoboundaries":
            continue
        country_boundary_urls[code] = {
            nivel: url_for("static", filename=caminho)
            for nivel, caminho in info["boundary_files"].items()
        }
    cloud_bboxes = {code: info["cloud_grid_bbox"] for code, info in countries.COUNTRIES.items()}
    return {
        "country_by_site": models.get_all_site_countries(),
        "country_boundary_urls": country_boundary_urls,
        "cloud_bboxes": cloud_bboxes,
        # Todo pais do registro (nao so os ativos) -- usado pra restringir
        # a busca de localidade (Nominatim) do Mapa Interpolado aos paises
        # que o app atende, sem travar num so' -- precisa incluir um pais
        # sem fazenda nenhuma ainda, ja que a busca serve justamente pra
        # ajudar a criar o primeiro ponto la'.
        "country_codes_nominatim": ",".join(code.lower() for code in countries.COUNTRIES),
    }


@app.route("/mapa")
@login_required
def mapa():
    if not current_user.is_cliente and not pode_acessar_aba("mapa"):
        abort(403)
    contexto = _contexto_mapa()
    return render_template("mapa.html", **contexto)


def _contexto_mapa():
    """Variaveis do template da aba Mapa (usadas tambem pelo Mapa 1)."""
    _maybe_auto_refresh()  # silencioso -- nao avisa mais no topo da pagina, so acontece
    if current_user.is_admin:
        permitted = _sites_ativos_para_admin()  # admin ve todas as fazendas ativas
    else:
        permitted = set(models.get_user_permitted_site_names(int(current_user.id)))
        if not permitted:
            return {"sites_data": [], "no_access": True}
    cards_by_site = _cards_by_site_all(permitted, _load_translations())
    coords = _coords_all()
    virtual_names = models.virtual_farm_site_names()
    sites_plano = models.sites_de_clientes()
    site_countries = models.get_all_site_countries()
    active_countries = countries.active_country_codes(site_countries)
    sites_data = []

    def _plotar_site(site, lat, lon, cards, tipo=""):
        # Mesmo limiar que ja esconde as caixas de doenca no Painel (ver
        # _nivel_dados_defasados/DADOS_BLOQUEIO_DIAS) -- fazenda sem leitura
        # nova ha mais de 15 dias entra como "inativa" no mapa: pino menor
        # e tooltip so' com o nome (ver mapa.html), pra nao passar uma falsa
        # impressao de leitura recente.
        inativo = _nivel_dados_site(site, cards) == "bloqueado"
        sites_data.append({
            "site": site,
            "nome_exibicao": _nome_exibicao(site),
            "lat": lat,
            "lon": lon,
            "virtual": site in virtual_names,
            "de_plano": site in sites_plano,
            "tipo": tipo,
            "cards": sorted(cards, key=lambda c: c["doenca"]),
            "ultima_leitura": models.fmt_data_br(max(c["data"] for c in cards)) if cards else "-",
            "inativo": inativo,
        })

    for site, cards in cards_by_site.items():
        if site not in coords or not cards:
            continue  # fazenda sem coordenada, ou fazenda virtual sem estacao real no raio -- nao da pra plotar
        lat, lon = coords[site]
        _plotar_site(site, lat, lon, cards)

    # Pontos "so' clima" (ver mapa_interpolado/create_virtual_farm) sempre
    # aparecem no mapa, mesmo sem nenhuma fazenda real por perto -- nao
    # existe doenca nenhuma pra estimar aqui, entao o filtro "sem card =
    # nao plota" (acima) nao se aplica a eles.
    for vf in models.get_all_virtual_farms():
        if vf.get("tipo") != "clima":
            continue
        if permitted is not None and vf["site_name"] not in permitted:
            continue
        _plotar_site(vf["site_name"], vf["lat"], vf["lon"], [], tipo="clima")

    sites_data.sort(key=lambda s: _ordem_fazenda(s["site"]))
    # Fronteira desenhada mesmo sem fazenda no pais, desde que o pais ja'
    # tenha integracao de estacao oficial de verdade funcionando (Chile
    # via DMC) -- pedido explicito ("aplicar somente se tiver estacao no
    # pais"). Pinos de estacao sairam do Mapa (pedido do usuario, 16/10/2026).
    active_country_codes_mapa = sorted(active_countries | countries.paises_com_estacoes())
    if not _ve_numero_esporos():
        # Cliente sem "esporos_numero": nem o numero vai pra pagina (so' o nivel).
        for site_info in sites_data:
            for c in site_info.get("cards") or []:
                c["concentracao"] = None
    return dict(
        sites_data=sites_data, no_access=False,
        abrir_no_estado=not current_user.is_admin and len(permitted) == 1,
        active_country_codes_mapa=active_country_codes_mapa,
        **_country_map_context(),
    )


def _fito_acerto(site, doenca_en):
    """Acerto do IRF previsto por faixa (dias ja' passados): desta fazenda e de todas."""
    hoje = _hoje_cuiaba().isoformat()
    desta = models.fito_acerto_previsoes(hoje, site, doenca_en)
    todas = models.fito_acerto_previsoes(hoje, doenca_en=doenca_en)
    linhas = []
    for faixa in ("Baixo", "Médio", "Alto", "Muito alto"):
        d, t = desta.get(faixa) or {"previsoes": 0, "com_evento": 0}, todas.get(faixa) or {"previsoes": 0, "com_evento": 0}
        linhas.append({"faixa": faixa, "desta": d, "todas": t})
    return linhas


def _fito_tela_eventos(escolhida, ativos, pontos):
    """Eventos e IIH da fazenda escolhida, com a comparacao contra a regra de risco atual (`calc_risco_diario_pct`
    com os parametros do modelo, nas mesmas horas): dia de 100% sem evento = horas favoraveis nao continuas."""
    site = escolhida["site_name"]
    horas, agora, _q = fito_proc._horas_da_fazenda(escolhida["ponto_principal"], escolhida["ponto_reserva"], pontos, {})
    por_dia = {}
    for t, v in horas.items():
        por_dia.setdefault(t[:10], []).append({"temp": v[0], "umidade": v[1], "chuva": v[2] if len(v) > 2 else 0})
    inicio14 = (_hoje_cuiaba() - timedelta(days=13)).isoformat()
    resultado = []
    for m in ativos:
        indices = models.fito_indices(site, m["doenca_en"])
        if not indices:
            continue
        lista = models.fito_eventos(site, m["doenca_en"])
        dias_com_evento = set()
        for e in lista:
            if e["origem"] != "observado":
                continue
            t = e["inicio"]
            while t <= e["fim"]:
                dias_com_evento.add(t[:10])
                t = (datetime.fromisoformat(t) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
        doenca_regra = {"germ_temp_min": m["temp_min"], "germ_temp_max": m["temp_max"], "germ_ur_min": m["ur_min"],
                        "germ_agua_livre_inibe": m["agua_livre_inibe"], "germ_molhamento_horas": m["molhamento_min_h"]}
        cem = sem_evento = 0
        for d in indices:
            d["risco_atual"] = calc_risco_diario_pct(doenca_regra, por_dia.get(d["data"]))
            d["tem_evento"] = d["data"] in dias_com_evento
            if d["risco_atual"] == 100:
                cem += 1
                sem_evento += 0 if d["tem_evento"] else 1
        resultado.append({
            "doenca_en": m["doenca_en"], "nome_pt": m["nome_pt"], "modelo": m,
            "dias": [d for d in indices if d["data"] >= inicio14],
            "eventos": [e for e in lista if e["fim"] >= (_hoje_cuiaba() - timedelta(days=30)).isoformat()],
            "total_eventos": sum(1 for e in lista if e["origem"] == "observado"),
            "comparacao": {"dias_100": cem, "com_evento": cem - sem_evento, "sem_evento": sem_evento},
            "hoje": indices[-1], "previsao": models.fito_previsao(site, m["doenca_en"]),
            "acerto": _fito_acerto(site, m["doenca_en"]),
            "grafico": {"datas": [d["data"] for d in indices[-120:]], "iih": [d["iih"] for d in indices[-120:]],
                        "horas": [d["horas_favoraveis"] for d in indices[-120:]]},
        })
    return resultado


def _fito_graficos_14_5(dias_clima, inoculo, infeccao):
    """Series da fazenda escolhida na janela da aba Graficos (pedido do Alan, 10/12/2026): 14 dias ate' hoje + 5 de
    previsao. Clima do ponto principal; esporos e IIH so' no passado; IRF do dia so' nos dias da previsao."""
    hoje = _hoje_cuiaba()
    datas = [(hoje + timedelta(days=k)).isoformat() for k in range(-13, 6)]
    hoje_iso = hoje.isoformat()
    clima = {d["data"]: d for d in dias_clima}

    def serie(por_data, campo, filtro=lambda d: True):
        return [por_data[d][campo] if d in por_data and filtro(d) else None for d in datas]

    g = {"datas": datas, "hoje": hoje_iso, "previsao": 5,
         "temp": serie(clima, "temp_media"), "temp_min": serie(clima, "temp_min"), "temp_max": serie(clima, "temp_max"),
         "ur": serie(clima, "ur_media"), "chuva": serie(clima, "chuva_mm")}
    if inoculo:
        gravado = {d["data"]: d for d in inoculo[0]["gravado"]}
        g["esporos"] = serie(gravado, "concentracao", lambda d: d <= hoje_iso)
        g["atencao"] = inoculo[0]["grafico"]["atencao"]
        g["perigo"] = inoculo[0]["grafico"]["perigo"]
    if infeccao:
        x = infeccao[0]
        indices = {d["data"]: d for d in x["dias"]}
        previsao = {p["data_alvo"]: p for p in x["previsao"]}
        g["iih"] = serie(indices, "iih", lambda d: d <= hoje_iso)
        g["irf"] = serie(previsao, "irf", lambda d: d > hoje_iso)
        g["horas"] = [indices[d]["horas_favoraveis"] if d <= hoje_iso and d in indices
                      else previsao[d]["horas_favoraveis"] if d > hoje_iso and d in previsao else None for d in datas]
        g["protecao"] = [round(100 * (indices[d]["protecao"] or 0)) if d <= hoje_iso and d in indices
                         else round(100 * (previsao[d]["protecao"] or 0)) if d > hoje_iso and d in previsao
                         else None for d in datas]
    return g


_FITO_ORDEM_FAIXA = {"Muito alto": 3, "Alto": 2, "Médio": 1, "Baixo": 0}


def _fito_modelos_da_tela(brasil, traducoes, monitoradas):
    """Modelos ativos das doencas do Brasil, com nome, o que falta e o grupo (1a cultura na ordem das culturas)."""
    culturas = models.get_culturas_ativas()
    ativos = []
    for m in models.fito_modelos(so_ativos=True):
        if m["doenca_en"] not in brasil:
            continue
        t = traducoes.get(m["doenca_en"]) or {}
        m["nome_pt"] = t.get("nome_pt") or m["doenca_en"]
        m["nome_cientifico"] = t.get("nome_cientifico")
        m["anteriores"] = [v for v in models.fito_modelos(m["doenca_en"]) if v["id"] != m["id"]]
        m["falta"] = [fito_modelos.FALTA_CADASTRO.get(c, fito_modelos.ROTULOS.get(c, c).lower())
                      for c in fito_eventos.parametros_faltando(m)]
        m["monitorada"] = m["doenca_en"] in monitoradas
        m["grupo"] = next((c for c in culturas if c in m["culturas"]), m["culturas"][0] if m["culturas"] else "")
        ativos.append(m)
    ordem = {c: i for i, c in enumerate(culturas)}
    ativos.sort(key=lambda m: (m["grupo"] == "", ordem.get(m["grupo"], len(ordem)), _chave_alfabetica(m["nome_pt"])))
    grupos = []
    for m in ativos:
        if not grupos or grupos[-1]["cultura"] != m["grupo"]:
            grupos.append({"cultura": m["grupo"], "modelos": []})
        grupos[-1]["modelos"].append(m)
    return ativos, grupos


def _fito_painel(site, ativos):
    """Uma linha por doenca do Brasil na fazenda: esporos, IIH, IRF e eventos dos ultimos 30 dias, das mais urgentes
    (IRF, depois IIH) pras menos."""
    painel = models.fito_painel_fazenda(site, (_hoje_cuiaba() - timedelta(days=30)).isoformat())
    linhas = []
    for m in ativos:
        p = painel.get(m["doenca_en"]) or {}
        indice = p.get("indice") or {}
        linhas.append({"modelo": m, "inoculo": p.get("inoculo"), "indice": indice, "eventos": p.get("eventos", 0),
                       "assumida": bool((indice.get("qualidade") or {}).get("pressao_assumida"))})
    linhas.sort(key=lambda l: (-_FITO_ORDEM_FAIXA.get(l["indice"].get("irf_faixa"), -1),
                               -_FITO_ORDEM_FAIXA.get(l["indice"].get("iih_faixa"), -1),
                               -(l["indice"].get("irf") or 0), -(l["indice"].get("iih") or 0),
                               _chave_alfabetica(l["modelo"]["nome_pt"])))
    return linhas


@app.route("/inteligencia")
@login_required
@master_required
def inteligencia():
    """Inteligência Fitossanitária (modo sombra, so' Master): um modelo por doenca do Brasil de Doenças e Culturas
    (pedido do Alan, 10/12/2026), processamento diario, clima diario (E1), pressao de inoculo (E2), eventos + IIH
    (E3) e IRF + previsao de 5 dias (E4) por fazenda -- painel com todas as doencas e o detalhe de uma, cada um com
    a conferencia contra os dados de agora."""
    brasil = _fito_sincronizar_modelos()
    traducoes = models.get_all_disease_translations()
    ativos, grupos_modelos = _fito_modelos_da_tela(brasil, traducoes, set(data_reader.sites_por_doenca()))
    ligacoes, pontos, resumo = models.fito_site_clima(), models.fito_pontos_clima(), models.fito_resumo_clima()
    resumo_inoculo, resumo_indices = models.fito_resumo_inoculo(), models.fito_resumo_indices()
    for site, _doenca in resumo_inoculo:
        ligacoes.setdefault(site, {"site_name": site, "ponto_principal": None, "ponto_reserva": None})
    fazendas = sorted(ligacoes.values(), key=lambda l: _nome_exibicao(l["site_name"]).lower())
    for l in fazendas:
        l["nome"] = _nome_exibicao(l["site_name"])
        l["ponto"] = (pontos.get(l["ponto_principal"]) or {"chave": l["ponto_principal"]}) if l["ponto_principal"] else None
        l["resumo"] = resumo.get(l["ponto_principal"]) or {}
        l["reserva"] = pontos.get(l["ponto_reserva"]) if l["ponto_reserva"] else None
        indices = [dict(resumo_indices[(l["site_name"], m["doenca_en"])], nome_pt=m["nome_pt"])
                   for m in ativos if (l["site_name"], m["doenca_en"]) in resumo_indices]
        l["com_indices"] = len(indices)
        l["com_inoculo"] = sum(1 for m in ativos if (l["site_name"], m["doenca_en"]) in resumo_inoculo)
        l["iih_alto"] = sorted((i for i in indices if _FITO_ORDEM_FAIXA.get(i["iih_faixa"], 0) >= 2),
                               key=lambda i: -(i["iih"] or 0))
        l["irf_alto"] = sorted((i for i in indices if _FITO_ORDEM_FAIXA.get(i["irf_faixa"], 0) >= 2),
                               key=lambda i: -(i["irf"] or 0))
    escolhida = next((l for l in fazendas if l["site_name"] == request.args.get("fazenda")), None)
    dias, inoculo, painel, doenca_escolhida = [], [], [], None
    if escolhida:
        painel = _fito_painel(escolhida["site_name"], ativos)
        pedida = request.args.get("doenca")
        doenca_escolhida = next((l["modelo"] for l in painel if l["modelo"]["doenca_en"] == pedida), None)
        if doenca_escolhida is None and painel and (painel[0]["indice"] or painel[0]["inoculo"]):
            doenca_escolhida = painel[0]["modelo"]
    if escolhida and escolhida["ponto"]:
        ponto = escolhida["ponto"]
        inicio = (_hoje_cuiaba() - timedelta(days=14)).isoformat()
        dias = models.fito_clima_diario(ponto["chave"], inicio=inicio)
        # Conferencia: refaz a conta com as horas guardadas agora e compara com o que foi gravado.
        if ponto.get("tipo"):
            store_tipo = "estacoes" if ponto["tipo"] == "estacao_oficial" else "pontos"
            store_chave = ponto["chave"].split(":", 1)[1]
            horas, _hoje, _f = weather_forecast.horas_guardadas(store_tipo, store_chave)
            por_dia = {}
            for t, v in horas.items():
                por_dia.setdefault(t[:10], []).append(v)
            campos = ("temp_media", "temp_min", "temp_max", "ur_media", "horas_ur90", "chuva_mm", "horas_validas")
            for d in dias:
                agora = fito_clima.agregar_dia(por_dia.get(d["data"], []))
                d["confere"] = None if agora is None else all(agora[c] == d[c] for c in campos)
    if escolhida and doenca_escolhida:
        # Conferencia do inoculo: refaz a serie com as leituras de agora (CSV do BioScout / IDW) e compara.
        site, m = escolhida["site_name"], doenca_escolhida
        gravado = models.fito_inoculo(site, m["doenca_en"])
        if gravado:
            fontes = _fito_fontes_inoculo([m["doenca_en"]])
            inicio = (_hoje_cuiaba() - timedelta(days=13)).isoformat()
            refeito = {}
            if site in fontes["fazendas"]:
                refeito = {l["data"]: l for l in fito_inoculo.calcular(
                    site, m["doenca_en"], fontes["fazendas"][site], fontes["lookup"], fontes["hoje"])}
            campos = ("concentracao", "media_3d", "media_7d", "pressao", "tendencia", "status_bioscout", "origem")
            recentes = [dict(d) for d in gravado if d["data"] >= inicio]
            for d in recentes:
                r = refeito.get(d["data"])
                d["confere"] = None if r is None else all(r[c] == d[c] for c in campos)
            inoculo.append({
                "doenca_en": m["doenca_en"], "nome_pt": m["nome_pt"], "dias": recentes, "gravado": gravado,
                "grafico": {"datas": [d["data"] for d in gravado], "pressao": [d["pressao"] for d in gravado],
                            "media_7d": [d["media_7d"] for d in gravado],
                            "conc": [d["concentracao"] for d in gravado],
                            "perigo": next((d["limiar_perigo"] for d in reversed(gravado) if d["limiar_perigo"]), None),
                            "atencao": next((d["limiar_atencao"] for d in reversed(gravado) if d["limiar_atencao"]), None)},
            })
    aplicacoes_fazenda = None
    if escolhida:
        convertidas, falhas = fito_aplicacoes.converter(
            models.get_all_farm_aplicacoes().get(escolhida["site_name"], {}),
            models.get_all_farm_plantio().get(escolhida["site_name"], {}))
        for a in convertidas + falhas:
            a["safra_titulo"] = SAFRA_LABELS.get(a["safra"], a["safra"])
        aplicacoes_fazenda = {"convertidas": convertidas, "falhas": falhas}
    analise = campo = None
    if doenca_escolhida:
        # Analise sem registro de campo (esporos depois do risco) e com o campo, da doenca em todas as fazendas.
        indices_todos = models.fito_indices_todos(doenca_escolhida["doenca_en"])
        analise = fito_analise.validacao_por_esporos(indices_todos,
                                                      models.fito_inoculo_todos(doenca_escolhida["doenca_en"]))
        registros = models.fito_registros_campo(doenca_en=doenca_escolhida["doenca_en"])
        if registros:
            campo = fito_analise.validacao_campo(registros, indices_todos)
            for l in campo["linhas"]:
                l["nome_fazenda"] = _nome_exibicao(l["site_name"])
    historico = _fito_situacao_historico(pontos)
    infeccao = (_fito_tela_eventos(escolhida, [doenca_escolhida], pontos)
                if escolhida and escolhida["ponto"] and doenca_escolhida else [])
    graficos_fito = _fito_graficos_14_5(dias, inoculo, infeccao) if escolhida else None
    completos = sum(1 for m in ativos if not m["falta"])
    alertas, regras_alerta = _fito_tela_alertas(ativos, traducoes)
    abertos = models.fito_alertas_abertos_por_fazenda()
    for l in fazendas:
        l["alertas"] = abertos.get(l["site_name"], 0)
    return render_template(
        "inteligencia.html", modelos=ativos, grupos_modelos=grupos_modelos, grupos=fito_modelos.GRUPOS,
        rotulos={c[0]: c for c in fito_modelos.CAMPOS}, completos=completos,
        culturas=models.get_culturas_ativas(), processamentos=models.fito_processamentos(10), fazendas=fazendas,
        escolhida=escolhida, painel=painel, doenca_escolhida=doenca_escolhida, dias=dias, inoculo=inoculo,
        graficos_fito=graficos_fito,
        linha_escolhida=next((l for l in painel if doenca_escolhida
                              and l["modelo"]["doenca_en"] == doenca_escolhida["doenca_en"]), None),
        infeccao=infeccao, hoje=_hoje_cuiaba().isoformat(), hora_fito=HORA_FITO,
        aplicacoes_fazenda=aplicacoes_fazenda,
        protecao_param=fito_protecao.parametros(doenca_escolhida or {}),
        ultimo_dia=models.get_setting("fito_ultimo_dia"), analise=analise, campo=campo, historico=historico,
        inicio_historico=fito_inoculo.INICIO_HISTORICO, limite_arquivo=weather_forecast.LIMITE_ARQUIVO,
        alertas=alertas, alertas_por_cliente=_fito_alertas_por_cliente(alertas), regras_alerta=regras_alerta, gravidades=fito_alertas.GRAVIDADES,
        parametros_alerta=fito_alertas.PARAMETROS,
        alertas_fazenda=[a for a in alertas if escolhida and a["site_name"] == escolhida["site_name"]],
    )


@app.route("/inteligencia/modelo/<int:modelo_id>", methods=["POST"])
@login_required
@master_required
def inteligencia_modelo_salvar(modelo_id):
    modelo = models.fito_modelo(modelo_id)
    if not modelo:
        abort(404)
    campos, erro = fito_modelos.ler_formulario(request.form, set(models.get_culturas_ativas()), atual=modelo)
    if erro:
        return _save_response(erro, "inteligencia", ok=False)
    campos["segue_cadastro"] = fito_modelos.segue_cadastro(campos, modelo)
    if campos["segue_cadastro"]:
        # Seguindo Doenças e Culturas, as condicoes de la' nao sao copiadas pro modelo (lidas na hora).
        for c in fito_modelos.CAMPOS_CADASTRO:
            campos.pop(c, None)
    models.fito_atualizar_modelo(modelo_id, campos, por=current_user.username)
    if campos["segue_cadastro"] and not modelo.get("segue_cadastro"):
        # Voltou a seguir Doenças e Culturas: copia de la' na hora e recarrega pra mostrar os valores.
        _fito_sincronizar_modelos()
        return _save_response("Modelo voltou a seguir Doenças e Culturas.", "inteligencia", extra={"reload": True})
    return _save_response("Modelo salvo.", "inteligencia")


def _fito_tela_alertas(ativos, traducoes):
    """Alertas dos ultimos 30 dias (e os ainda nao resolvidos), abertos primeiro, depois pela gravidade."""
    regras = models.fito_regras_alerta()
    por_codigo = {r["codigo"]: r for r in regras}
    for r in regras:
        r["texto"] = fito_alertas.descricao(r)
    nomes = {m["doenca_en"]: m["nome_pt"] for m in ativos}
    alertas = models.fito_alertas(desde=(_hoje_cuiaba() - timedelta(days=30)).isoformat())
    clientes = {}
    for a in alertas:
        a["nome_fazenda"] = _nome_exibicao(a["site_name"])
        if a["site_name"] not in clientes:
            clientes[a["site_name"]] = _cliente_drive_da_fazenda(a["site_name"])
        a["cliente"] = clientes[a["site_name"]]
        a["nome_doenca"] = (nomes.get(a["doenca_en"]) or (traducoes.get(a["doenca_en"]) or {}).get("nome_pt")
                            or a["doenca_en"]) if a["doenca_en"] else ""
        a["titulo"] = (por_codigo.get(a["regra_codigo"]) or {}).get("titulo", a["regra_codigo"])
    estado = {"aberto": 0, "visto": 1, "resolvido": 2}
    alertas.sort(key=lambda a: (estado.get(a["estado"], 3), fito_alertas.ORDEM_GRAVIDADE.get(a["gravidade"], 3),
                                -int(a["data_ultima"].replace("-", "")), a["nome_fazenda"].lower()))
    return alertas, regras


def _fito_alertas_por_cliente(alertas):
    """Alertas agrupados pelo cliente da fazenda (o mesmo nome da pasta do Drive: grupo economico > dono > usuario
    ligado > "Sem cliente"); clientes com mais alertas abertos primeiro, "Sem cliente" no fim."""
    grupos = {}
    for a in alertas:
        g = grupos.setdefault(a["cliente"], {"cliente": a["cliente"], "alertas": [], "fazendas": set()})
        g["alertas"].append(a)
        g["fazendas"].add(a["site_name"])
    lista = list(grupos.values())
    for g in lista:
        g["abertos"] = sum(1 for a in g["alertas"] if a["estado"] == "aberto")
        g["vistos"] = sum(1 for a in g["alertas"] if a["estado"] == "visto")
        g["resolvidos"] = sum(1 for a in g["alertas"] if a["estado"] == "resolvido")
        g["altas"] = sum(1 for a in g["alertas"] if a["estado"] == "aberto" and a["gravidade"] == "alta")
        g["fazendas"] = len(g["fazendas"])
    lista.sort(key=lambda g: (g["cliente"] == "Sem cliente", -g["abertos"], -g["altas"], -g["vistos"],
                              g["cliente"].lower()))
    return lista


@app.route("/inteligencia/alerta/<int:alerta_id>/<acao>", methods=["POST"])
@login_required
@master_required
def inteligencia_alerta_marcar(alerta_id, acao):
    if acao not in ("visto", "resolvido", "aberto") or not models.fito_alerta(alerta_id):
        abort(404)
    models.fito_marcar_alerta(alerta_id, acao, por=current_user.username)
    return _save_response({"visto": "Marcado como visto.", "resolvido": "Marcado como resolvido.",
                           "aberto": "Aberto de novo."}[acao], "inteligencia", extra={"estado": acao})


@app.route("/inteligencia/regra/<codigo>", methods=["POST"])
@login_required
@master_required
def inteligencia_regra_salvar(codigo):
    regra = next((r for r in models.fito_regras_alerta() if r["codigo"] == codigo), None)
    if not regra:
        abort(404)
    gravidade = request.form.get("gravidade", regra["gravidade"])
    if gravidade not in dict(fito_alertas.GRAVIDADES):
        return _save_response("Gravidade inválida.", "inteligencia", ok=False)
    parametros = dict(regra["parametros"])
    for chave in parametros:
        if f"p_{chave}" not in request.form:
            continue
        rotulo, minimo, maximo, _fracao = fito_alertas.PARAMETROS.get(chave, (chave, None, None, False))
        try:
            valor = float(request.form[f"p_{chave}"].strip().replace(",", "."))
        except ValueError:
            return _save_response(f"{rotulo}: digite um número.", "inteligencia", ok=False)
        if minimo is not None and not (minimo <= valor <= maximo):
            return _save_response(f"{rotulo}: use um valor entre {minimo:g} e {maximo:g}.", "inteligencia", ok=False)
        parametros[chave] = valor
    models.fito_atualizar_regra_alerta(codigo, request.form.get("ativo") == "1", gravidade, parametros,
                                       por=current_user.username)
    return _save_response('Regra salva. Vale na próxima rodada (ou em "Processar agora").', "inteligencia")


def _fito_situacao_historico(pontos):
    """Clima historico (base de arquivo) dos pontos Open-Meteo: quantos dias faltam e quantos ja' foram buscados."""
    om = {c: dict(p, store_chave=c.split(":", 1)[1]) for c, p in pontos.items() if p.get("tipo") == "open_meteo"}
    falta = fito_hist.faltando(om, _hoje_cuiaba().isoformat())
    guardados = models.fito_dias_clima_horario()
    return {"pontos": len(om), "faltam": sum(len(d) for d in falta.values()),
            "pontos_faltando": sum(1 for d in falta.values() if d),
            "guardados": sum(len(guardados.get(c, ())) for c in om)}


_FITO_BASE_COLUNAS = (
    ("Fazenda", "fazenda"), ("Doença", "doenca"), ("Data", "data"), ("Clima (origem)", "clima_origem"),
    ("Temp. média (°C)", "temp_media"), ("Temp. mín. (°C)", "temp_min"), ("Temp. máx. (°C)", "temp_max"),
    ("UR média (%)", "ur_media"), ("Horas UR ≥ 90%", "horas_ur90"), ("Chuva (mm)", "chuva_mm"),
    ("Esporos/m³", "concentracao"), ("Esporos média 7 d", "media_7d"), ("Status BioScout", "status_bioscout"),
    ("Esporos (origem)", "esporos_origem"), ("Pressão de inóculo", "pressao_inoculo"),
    ("Horas favoráveis", "horas_favoraveis"), ("Severidade do dia", "severidade_dia"), ("IIH", "iih"),
    ("IIH faixa", "iih_faixa"), ("IRF", "irf"), ("IRF faixa", "irf_faixa"), ("Campo: apareceu", "campo_presente"),
    ("Campo: severidade %", "campo_severidade"),
)


@app.route("/inteligencia/base.csv")
@login_required
@master_required
def inteligencia_base_csv():
    """Base para analise (pedido do Alan, 10/12/2026): uma linha por fazenda x doenca x dia com clima, esporos,
    indices do motor e o registro de campo do dia. CSV com ";" e virgula decimal (abre direto no Excel)."""
    doenca = request.args.get("doenca") or None
    traducoes = models.get_all_disease_translations()
    nomes = {}

    def numero(v):
        return "" if v is None else (f"{v:.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)).replace(".", ",")

    def linhas():
        yield "\ufeff" + ";".join(c[0] for c in _FITO_BASE_COLUNAS) + "\r\n"
        for r in models.fito_base_analise(doenca):
            if r["site_name"] not in nomes:
                nomes[r["site_name"]] = _nome_exibicao(r["site_name"])
            r["fazenda"] = nomes[r["site_name"]]
            r["doenca"] = (traducoes.get(r["doenca_en"]) or {}).get("nome_pt") or r["doenca_en"]
            r["data"] = f"{r['data'][8:10]}/{r['data'][5:7]}/{r['data'][0:4]}"
            if r["campo_presente"] is not None:
                r["campo_presente"] = "sim" if r["campo_presente"] else "não"
            celulas = []
            for _rotulo, k in _FITO_BASE_COLUNAS:
                v = r.get(k)
                texto = numero(v) if isinstance(v, (int, float)) else (v or "")
                celulas.append(texto.replace(";", ",").replace("\n", " "))
            yield ";".join(celulas) + "\r\n"
    nome = (traducoes.get(doenca) or {}).get("nome_pt") if doenca else None
    return Response(stream_with_context(linhas()), mimetype="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{_nome_arquivo("BaseInteligencia", "csv", nome)}"'})


@app.route("/inteligencia/buscar-faltantes", methods=["POST"])
@login_required
@master_required
def inteligencia_buscar_faltantes():
    """Botao "Buscar dados faltantes" (pedido do Alan, 10/12/2026): pra cada doenca do Brasil com germinacao em
    branco em Doenças e Culturas, procura na pesquisa do site (`_buscar_germinacao`) e grava SO' nos campos vazios.
    O que nada acha fica na lista "Precisa de validação do agrônomo"."""
    info = models.get_all_disease_info()
    gravadas = []
    for en in _fito_doencas_brasil():
        d = info.get(en) or {}
        atuais = {"temp_min": d.get("germ_temp_min"), "temp_max": d.get("germ_temp_max"),
                  "ur_min": d.get("germ_ur_min"), "molhamento_horas": d.get("germ_molhamento_horas")}
        vazios = [k for k, v in atuais.items() if v is None]
        if not vazios:
            continue
        busca, pesquisa = _buscar_germinacao(dict(d, display_name_en=en))
        if not pesquisa:
            continue
        novos = {k: pesquisa[k] for k in vazios if pesquisa.get(k) is not None}
        if not novos:
            continue
        atuais.update(novos)
        inibe = pesquisa["agua_livre_inibe"] if len(vazios) == 4 else d.get("germ_agua_livre_inibe")
        models.save_disease_germ_limits(en, atuais["temp_min"], atuais["temp_max"], atuais["ur_min"],
                                        atuais["molhamento_horas"], inibe)
        gravadas.append(f"{d.get('nome_pt') or en} ({busca})")
    _fito_sincronizar_modelos()
    if gravadas:
        flash(f"Gravado em Doenças e Culturas: {'; '.join(gravadas)}.", "success")
    else:
        flash("Nenhum dado novo encontrado: o que falta está na lista \"Precisa de validação do agrônomo\".", "info")
    return redirect(url_for("inteligencia"))


@app.route("/inteligencia/modelo/<int:modelo_id>/nova-versao", methods=["POST"])
@login_required
@master_required
def inteligencia_modelo_nova_versao(modelo_id):
    if not models.fito_nova_versao(modelo_id, por=current_user.username):
        abort(404)
    flash("Nova versão criada. As anteriores ficam guardadas.", "success")
    return redirect(url_for("inteligencia"))


@app.route("/inteligencia/processar", methods=["POST"])
@login_required
@master_required
def inteligencia_processar():
    """"Processar agora" (Master): refaz o clima diario na hora, em segundo plano. `completo=1` refaz todo o
    historico guardado (senao os ultimos 15 dias + previsao)."""
    if fito_proc.estado()["rodando"]:
        return jsonify(ok=True)
    completo = request.args.get("completo") == "1"
    historico = request.args.get("historico") == "1"
    quem = current_user.username

    def rodar():
        try:
            _fito_rodada(tipo="manual", completo=completo, disparado_por=quem, historico=historico)
        except Exception as exc:
            print(f"[inteligencia] processamento manual falhou: {exc}")
    threading.Thread(target=rodar, daemon=True).start()
    if request.headers.get("X-Progresso") == "1":
        return jsonify(ok=True)
    flash("Processamento iniciado.", "success")
    return redirect(url_for("inteligencia"))


@app.route("/mapa-1")
@master_required
def mapa_1():
    """Mapa 1 (pedido do Alan, 03/12/2026): a aba Mapa + a area de atendimento por assinatura (de Planos e
    Valores) + o "mapa de doencas" que passa de doenca em doenca a cada segundo, pelas culturas e estacoes
    escolhidas. A configuracao (paises atendidos, raio por estado) continua so' em Planos e Valores."""
    contexto = _contexto_mapa()
    estacoes = _estacoes_atendimento()
    sites_reais = {e["site"] for e in estacoes}
    doencas = {}
    for site, cards in _cards_by_site_all(sites_reais, _load_translations()).items():
        for c in cards:
            doencas.setdefault(c["doenca_en"], {"nome": c["doenca"], "leituras": {}})["leituras"][site] = {
                "status": c["status"], "valor": c.get("concentracao"), "data": models.fmt_data_br(c["data"])}
    doenca_culturas = models.get_doenca_culturas()
    for en, d in doencas.items():
        d["culturas"] = sorted(doenca_culturas.get(en) or [])
    return render_template(
        "mapa.html", mapa1=True, **contexto,
        mapa1_dados={
            "estacoes": estacoes, "config": _atendimento_config(),
            "planos": [{"id": p["id"], "nome": p["nome"], "raio": p.get("raio_km") or 0} for p in models.get_planos()],
            "doencas": dict(sorted(doencas.items(), key=lambda kv: kv[1]["nome"])),
            "culturas": [c for c in models.get_culturas() if c],
        },
    )


@app.route("/mapa-interpolado")
@aba_required("mapa_interpolado")
def mapa_interpolado():
    """Versao "duplicada" do Mapa pra admin criar pontos estimados (sem
    estacao fisica) -- a concentracao de cada doenca nesses pontos e'
    interpolada (IDW) a partir das fazendas reais dentro do raio
    escolhido (ver `virtual_farms.py`). So admin ve essa tela (criar um
    ponto estimado e' uma configuracao, tipo as outras em
    "Configuracoes")."""
    cards_reais = get_dashboard_data(None, _load_translations())
    coords_reais = data_reader.read_site_coordinates()
    # Desativada so' some do que e' EXIBIDO (sites_data) -- cards_reais/
    # coords_reais continuam cheios, ja que sao a base de interpolacao
    # (IDW) dos pontos virtuais logo abaixo (nao pode encolher so' porque
    # uma fazenda vizinha foi desativada).
    desativadas = models.get_deactivated_site_names()
    clientes_site = models.clientes_por_site()
    sites_plano = set(clientes_site)

    sites_data = []
    for site, cards in cards_reais.items():
        if site not in coords_reais or site in desativadas:
            continue
        lat, lon = coords_reais[site]
        sites_data.append({
            "site": site, "nome_exibicao": _nome_exibicao(site), "lat": lat, "lon": lon, "virtual": False,
            "cards": sorted(cards, key=lambda c: c["doenca"]),
            "ultima_leitura": models.fmt_data_br(max(c["data"] for c in cards)),
            # Mesmo padrao de pino do Mapa normal (ver mapa.html/app.mapa):
            # sem leitura nova ha mais de 15 dias = pino menor e tooltip so
            # com o nome, ver _nivel_dados_defasados/DADOS_BLOQUEIO_DIAS.
            "inativo": _nivel_dados_site(site, cards) == "bloqueado",
        })

    site_countries = models.get_all_site_countries()
    pontos_virtuais = []
    planos_proprios = models.get_planos_fazendas()
    # Estacoes ativas (fazenda real com coordenada, nao oculta e com leitura
    # recente) pra mostrar as mais proximas do ponto fora da cobertura
    # (pedido do Alan, 05/12/2026).
    estacoes_ativas = {s["site"]: (s["lat"], s["lon"]) for s in sites_data if not s["inativo"]}
    for vf in models.get_all_virtual_farms():
        tipo = vf.get("tipo") or "doenca"
        if tipo == "clima":
            # Ponto so' pra dar clima de referencia ao cliente -- nao
            # tenta interpolar doenca nenhuma (nem faz sentido: nao ha'
            # concentracao de esporo pra estimar aqui, so' temperatura/
            # umidade/previsao, que ja vem de `_weather_coords_all` na
            # coordenada do ponto ou da estacao escolhida abaixo, exatamente
            # como pra uma fazenda real -- ver `_get_weather_for_site`).
            cards, estacoes_usadas = [], []
        else:
            cards, estacoes_usadas = virtual_farms.interpolar_cards(
                vf["lat"], vf["lon"], vf["raio_km"], cards_reais, coords_reais
            )
        _pais_code_vf = site_countries.get(vf["site_name"], countries.DEFAULT_COUNTRY)
        pontos_virtuais.append({
            **vf,
            "tipo": tipo,
            "criado_em": models.fmt_data_br(vf["criado_em"]),
            "cards": cards,
            "estacoes_usadas": estacoes_usadas,
            "country_code": _pais_code_vf,
            "pais_nome": countries.get_country(_pais_code_vf)["nome"],
            "ativo": vf["site_name"] not in desativadas,
            "cliente": clientes_site.get(vf["site_name"]),
            "grupo": _grupo_economico_da_fazenda(vf["site_name"]),
            "plano_proprio": planos_proprios.get(vf["site_name"]) or {},
            "fora_cobertura": tipo == "doenca" and not estacoes_usadas,
            "estacoes_proximas": _estacoes_mais_proximas(vf["lat"], vf["lon"], estacoes_ativas)
            if tipo == "doenca" and not estacoes_usadas else [],
        })
        # Fazenda do cliente (plano) aparece sempre, com o pino verde-claro, mesmo
        # sem fazenda real no raio ainda (pedido do Alan, 08/11/2026).
        fora = tipo == "doenca" and not estacoes_usadas
        if (cards or fora or tipo == "clima" or vf["site_name"] in sites_plano) and vf["site_name"] not in desativadas:
            sites_data.append({
                "site": vf["site_name"], "nome_exibicao": vf["nome"], "lat": vf["lat"], "lon": vf["lon"], "virtual": True,
                "de_plano": vf["site_name"] in sites_plano,
                "tipo": tipo,
                "cards": cards,
                "ultima_leitura": models.fmt_data_br(max(c["data"] for c in cards)) if cards else "-",
                "raio_km": vf["raio_km"],
                "estacoes_usadas": estacoes_usadas,
                "inativo": bool(cards) and _nivel_dados_site(vf["site_name"], cards) == "bloqueado",
                "fora_cobertura": fora,
                "estacoes_proximas": pontos_virtuais[-1]["estacoes_proximas"],
            })

    sites_data.sort(key=lambda s: _ordem_fazenda(s["site"]))
    pontos_virtuais.sort(key=lambda p: _ordem_fazenda(p["site_name"]))
    # Sinal de celular no balao de cada fazenda (pedido do Alan, 01/11/2026);
    # fazenda fora do Brasil fica sem.
    linha_sinal = get_template_attribute("_sinal_celular.html", "linha")
    sinal_por_site = _sinal_das_fazendas([s["site"] for s in sites_data])
    for s in sites_data:
        if sinal_por_site.get(s["site"]):
            s["sinal_html"] = str(linha_sinal(sinal_por_site[s["site"]]))

    # Estudo de viabilidade (pedido do Alan, 12/11/2026): so' nesta tela,
    # nao vira fazenda nem liga em nada.
    pontos_estudo = []
    for pe in models.get_pontos_estudo():
        chave = f"estudo:{pe['id']}"
        pontos_estudo.append({
            **pe, "site_name": chave, "tipo": "estudo", "ativo": True, "grupo": pe.get("grupo_economico"),
            "criado_em": models.fmt_data_br(pe["criado_em"]),
            "pais_nome": countries.get_country(pe["country_code"])["nome"],
        })
        info = {
            "site": chave, "nome_exibicao": pe["nome"], "lat": pe["lat"], "lon": pe["lon"],
            "virtual": True, "tipo": "estudo", "cards": [], "raio_km": pe["raio_km"],
        }
        if pe["country_code"] == countries.DEFAULT_COUNTRY:
            sinal = sinal_celular.estimar(pe["lat"], pe["lon"], buscar_frequencias=False)
            if sinal:
                info["sinal_html"] = str(linha_sinal(sinal))
        sites_data.append(info)

    # Todo pais ativo (com fazenda/ponto marcado) MAIS todo pais que ja'
    # tem integracao de estacao oficial (`paises_com_estacoes`) -- a tela
    # serve pra criar o PRIMEIRO ponto de um pais novo, entao a fronteira
    # do Chile precisa aparecer mesmo sem fazenda la'. NAO inclui todo pais
    # do registro (baixaria ~14MB de contorno por visita a toa). Pinos de
    # estacao sairam daqui (pedido do usuario, 16/10/2026).
    active_interpolado = countries.active_country_codes(site_countries) | countries.paises_com_estacoes()
    info_cobertura = sinal_celular.info()

    return render_template(
        "mapa_interpolado.html", sites_data=sites_data, pontos_virtuais=pontos_virtuais,
        pontos_estudo=pontos_estudo, planos=models.get_planos(),
        grupos_economicos=sorted(set(models.grupos_economicos()) | {p["grupo"] for p in pontos_estudo if p["grupo"]}, key=str.lower),
        countries=countries.COUNTRIES, active_country_codes_interpolado=sorted(active_interpolado),
        # Sinal de celular (ex-aba Sinal telefonia): camada por operadora
        info_cobertura=info_cobertura,
        versao_cobertura=int(os.path.getmtime(sinal_celular.COBERTURA_PATH)) if info_cobertura.get("baixado_em") else 0,
        operadoras_sinal=[{"nome": o, "cor": sinal_celular.cor(o)} for o in sinal_celular.operadoras()],
        **_country_map_context(),
    )


def _estacoes_mais_proximas(lat, lon, estacoes, n=3):
    """As n estacoes (fazendas reais) mais proximas: nome e distancia em km
    e em metros."""
    dist = sorted(
        (virtual_farms._haversine_km(lat, lon, elat, elon), site) for site, (elat, elon) in estacoes.items()
    )[:n]
    return [{
        "nome": _nome_exibicao(site), "km": round(d, 1), "m": int(round(d * 1000)),
        "km_txt": f"{d:,.1f}".replace(",", "X").replace(".", ",").replace("X", "."),
        "m_txt": f"{int(round(d * 1000)):,}".replace(",", "."),
    } for d, site in dist]


@app.route("/solo")
@aba_required("solo")
def solo():
    """Tipo de solo de cada fazenda (real ou virtual/estimada) + mapa com
    as zonas de solo do Brasil coloridas por cima -- mesmo esqueleto do
    Mapa Interpolado (fronteiras/tiles reaproveitados via
    `_country_map_context()`). O tipo de solo em si e' resolvido sozinho
    pela coordenada (`_auto_detectar_solos_novos`, hook em
    `_ensure_sites_synced`) -- essa rota so' le' o que ja' foi resolvido
    e cacheado (`models.get_all_site_solos`), nunca recalcula na hora."""
    coords = _coords_all()
    virtual_names = models.virtual_farm_site_names()
    site_solos = models.get_all_site_solos()

    sites_data = []
    for site, (lat, lon) in coords.items():
        sites_data.append({
            "site": site,
            "nome_exibicao": _nome_exibicao(site),
            "lat": lat, "lon": lon,
            "virtual": site in virtual_names,
            "solo": site_solos.get(site),
        })
    sites_data.sort(key=lambda s: _ordem_fazenda(s["site"]))

    return render_template(
        "solo.html", sites_data=sites_data,
        soil_geojson_url=url_for("static", filename="soils/br_solos.geojson"),
        cores_por_ordem=soil_service.CORES_POR_ORDEM, cor_default=soil_service.COR_DEFAULT,
    )


@app.route("/mapa-interpolado/detectar-pais")
@aba_required("mapa_interpolado")
def detectar_pais_ponto_virtual():
    """Pais de uma coordenada (contorno oficial completo de TODO pais
    cadastrado, nao so' os ativos -- ver `countries.detectar_pais_por_coordenada`)
    pra preencher sozinho o seletor de Pais ao clicar/arrastar o pino no
    Mapa Interpolado. Fica no backend (em vez de testar no navegador contra
    o GeoJSON do contorno) justamente pra poder detectar QUALQUER um dos
    12 paises registrados sem precisar baixar o contorno de todos eles no
    navegador so' pra cobrir esse caso (ver o cuidado ja tomado com
    `paises_com_estacoes`/leveza)."""
    try:
        lat = float(request.args.get("lat"))
        lon = float(request.args.get("lon"))
    except (TypeError, ValueError):
        abort(400)
    return jsonify({"country_code": countries.detectar_pais_por_coordenada(lat, lon)})


@app.route("/mapa-interpolado/nuvens-grade", methods=["POST"])
@login_required
def nuvens_grade():
    """Devolve a previsao de nuvens (6 dias) pra uma grade de coordenadas
    -- usado pela camada de nuvens do Mapa e do Mapa Interpolado, que cobre
    o Brasil inteiro (mesma logica de "cobrir o pais todo" ja usada pras
    divisas de municipio: o frontend recorta a grade pelo contorno oficial
    do Brasil, aqui so' busca o clima dos pontos que sobraram). Um unico
    pedido em lote pra Open-Meteo (aceita varias coordenadas separadas por
    virgula numa chamada so'), em vez de uma chamada por ponto da grade.
    So' login (nao precisa ser admin) -- o Mapa normal, usado por qualquer
    usuario, tambem tem essa camada."""
    corpo = request.get_json(silent=True) or {}
    lats = corpo.get("lats") or []
    lons = corpo.get("lons") or []
    if not lats or len(lats) != len(lons):
        abort(400)
    if len(lats) > 600:
        abort(400)
    return jsonify(weather_forecast.get_cloud_forecast_grid(lats, lons))


@app.route("/mapa-interpolado/chuva-grade", methods=["POST"])
@login_required
def chuva_grade():
    """Mesma mecanica de `nuvens_grade` (grade em lote, uma unica chamada
    Open-Meteo), so' que chuva acumulada (mm) em vez de nuvens -- usada
    pelo heatmap de chuva do Mapa Interpolado (ver
    weather_forecast.get_rain_forecast_grid)."""
    corpo = request.get_json(silent=True) or {}
    lats = corpo.get("lats") or []
    lons = corpo.get("lons") or []
    if not lats or len(lats) != len(lons):
        abort(400)
    if len(lats) > 3000:
        abort(400)
    if corpo.get("sem_esperar"):
        resultado = weather_forecast.get_rain_forecast_grid(lats, lons, esperar=False)
        if resultado is None:
            return jsonify({"pendente": True, "pct": weather_forecast.progresso_grade("chuva", lats, lons) or 0}), 202
        return jsonify(resultado)
    return jsonify(weather_forecast.get_rain_forecast_grid(lats, lons))


@app.route("/sinal-telefonia")
@login_required
def sinal_telefonia():
    """A aba Sinal telefonia virou camada do Mapas de Estudo (pedido do
    Alan, 01/11/2026) -- link antigo cai la'."""
    return redirect(url_for("mapa_interpolado"))


@app.route("/sinal-telefonia/tile/<operadora>/<int:z>/<int:x>/<int:y>.png")
@aba_required("mapa_interpolado")
def sinal_telefonia_tile(operadora, z, x, y):
    if operadora not in sinal_celular.PRINCIPAIS or not (0 <= z <= 18 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        abort(404)
    resp = app.response_class(sinal_celular.tile(operadora, z, x, y), mimetype="image/png")
    resp.headers["Cache-Control"] = "private, max-age=86400"  # URL muda (?v=) quando a base e' baixada de novo
    return resp


@app.route("/sinal-telefonia/atualizar", methods=["POST"])
@master_required
def atualizar_cobertura_anatel():
    """Baixa de novo os mapas de cobertura da Anatel (o agendador ja' faz
    sozinho uma vez por mes)."""
    sinal_celular.atualizar_em_segundo_plano(forcar=True)
    if request.headers.get("X-Progresso") == "1":
        return jsonify(ok=True)
    flash("Baixando os mapas de cobertura da Anatel -- leva alguns minutos. Recarregue a página para acompanhar.", "success")
    return redirect(url_for("mapa_interpolado"))


@app.route("/sinal-celular")
@aba_required("mapa_interpolado")
def sinal_celular_ponto():
    try:
        lat, lon = float(request.args.get("lat")), float(request.args.get("lon"))
    except (TypeError, ValueError):
        abort(400)
    if not _no_brasil(lat, lon):
        return jsonify({"operadoras": None, "html": "", "pendente": False, "fora_do_brasil": True})
    operadoras = sinal_celular.estimar(lat, lon)
    quadro = get_template_attribute("_sinal_celular.html", "quadro")
    # pendente: frequencias sendo consultadas na Anatel -- a tela pergunta de novo
    return jsonify({"operadoras": operadoras, "html": str(quadro(operadoras)),
                    "pendente": sinal_celular.frequencias_pendentes(lat, lon)})


def _ponto_estudo_do_form(site_name):
    """Ponto "Estudo de viabilidade" quando o site_name do formulario e'
    "estudo:<id>" (ver `mapa_interpolado`), senao None."""
    if not site_name.startswith("estudo:"):
        return None
    try:
        ponto = models.get_ponto_estudo(int(site_name.split(":", 1)[1]))
    except ValueError:
        ponto = None
    if not ponto:
        abort(404)
    return ponto


def _numero_do_form(texto):
    """Numero digitado com virgula ou ponto ("-12,5" = -12.5); None se invalido."""
    try:
        return float((texto or "").strip().replace(",", "."))
    except ValueError:
        return None


def _erros_novo_ponto(form):
    """Campo -> mensagem do que esta' errado no "Adicionar Ponto" (vazio = tudo certo)."""
    erros = {}
    nome = (form.get("nome") or "").strip()
    tipo = form.get("tipo", "doenca")
    if not nome:
        erros["nome"] = "Digite o nome da fazenda."
    elif tipo != "estudo" and any(vf["nome"].lower() == nome.lower() for vf in models.get_all_virtual_farms()):
        erros["nome"] = f"Já existe um ponto chamado '{nome}' -- escolha outro nome."
    raio = _numero_do_form(form.get("raio_km"))
    if raio is None or raio <= 0:
        erros["raio_km"] = "O raio precisa ser um número maior que zero."
    lat, lon = _numero_do_form(form.get("lat")), _numero_do_form(form.get("lon"))
    if lat is None or not -90 <= lat <= 90:
        erros["lat"] = "Latitude inválida: número entre -90 e 90 (toque no mapa ou digite, ex.: -12,5432)."
    if lon is None or not -180 <= lon <= 180:
        erros["lon"] = "Longitude inválida: número entre -180 e 180 (toque no mapa ou digite, ex.: -55,7211)."
    return erros


@app.route("/mapa-interpolado/adicionar/conferir", methods=["POST"])
@aba_required("mapa_interpolado")
def conferir_novo_ponto():
    """Confere o "Adicionar Ponto" ao sair de cada campo (pedido do Alan, 05/12/2026)."""
    return {"erros": _erros_novo_ponto(request.form)}


@app.route("/mapa-interpolado/adicionar", methods=["POST"])
@aba_required("mapa_interpolado")
def adicionar_ponto_virtual():
    por_fetch = request.headers.get("X-Autosave") == "1"
    erros = _erros_novo_ponto(request.form)
    if erros:
        if por_fetch:
            return {"ok": False, "erros": erros, "message": next(iter(erros.values()))}
        flash(next(iter(erros.values())), "error")
        return redirect(url_for("mapa_interpolado"))
    nome = request.form.get("nome", "").strip()
    lat, lon = _numero_do_form(request.form.get("lat")), _numero_do_form(request.form.get("lon"))
    raio_km = _numero_do_form(request.form.get("raio_km"))
    country_code = request.form.get("country_code", "BR")
    if country_code not in countries.COUNTRIES:
        country_code = countries.DEFAULT_COUNTRY
    grupo = (request.form.get("grupo_economico") or "").strip()[:40] or None
    tipo = request.form.get("tipo", "doenca")

    def _feito(mensagem):
        flash(mensagem, "success")
        if por_fetch:
            return {"ok": True, "message": mensagem, "url": url_for("mapa_interpolado") + "#pontos-criados"}
        return redirect(url_for("mapa_interpolado") + "#pontos-criados")

    if tipo == "estudo":
        models.criar_ponto_estudo(nome, lat, lon, raio_km, country_code, criado_por=current_user.username,
                                  grupo_economico=grupo)
        return _feito(f"Estudo de viabilidade '{nome}' criado.")
    if tipo not in ("doenca", "clima"):
        tipo = "doenca"
    try:
        novo_site = models.create_virtual_farm(
            nome, lat, lon, raio_km, criado_por=current_user.username, country_code=country_code, tipo=tipo
        )
    except sqlite3.IntegrityError:
        mensagem = f"Já existe um ponto estimado chamado '{nome}' -- escolha outro nome."
        if por_fetch:
            return {"ok": False, "erros": {"nome": mensagem}, "message": mensagem}
        flash(mensagem, "error")
        return redirect(url_for("mapa_interpolado"))
    if grupo:
        models.salvar_grupo_fazenda_dados(novo_site, grupo)
    if current_user.is_master:
        _gravar_plano_do_form(novo_site, request.form)
    return _feito(f"Ponto estimado '{nome}' criado -- defina quem pode vê-lo na aba Usuários.")


def _gravar_plano_do_form(site_name, form):
    """Plano + Cortesia ate' da fazenda (Mapas de Estudo; pedido do Alan, 23/11/2026). Devolve erro ou None."""
    plano_id = form.get("plano_id", type=int)
    if plano_id and not models.get_plano(plano_id):
        return "Plano inválido."
    validade = (form.get("cortesia_ate") or "").strip()
    if validade:
        try:
            validade = datetime.strptime(validade, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return "Data inválida."
    models.salvar_plano_fazenda(site_name, plano_id=plano_id or None, validade=validade or None)
    return None


@app.route("/mapa-interpolado/plano", methods=["POST"])
@master_required
def salvar_plano_ponto():
    site_name = request.form.get("site_name", "")
    if not models.get_virtual_farm(site_name):
        abort(404)
    if site_name in models.clientes_por_site():
        return _save_response("Fazenda de cliente do app: o plano vem da assinatura dele (aba Usuários).", "mapa_interpolado", ok=False)
    erro = _gravar_plano_do_form(site_name, request.form)
    if erro:
        return _save_response(erro, "mapa_interpolado", ok=False)
    return _save_response(f"Plano de '{_nome_exibicao(site_name)}' salvo.", "mapa_interpolado",
                          extra={"selo": str(selo_plano(site_name))})


def _resposta_ponto(mensagem, ok, url, site_name=None):
    """Resposta do Editar ponto: salvando sozinho (X-Autosave) volta JSON e a tela NAO recarrega (pedido do
    Alan, 13/11/2026) -- so' recarrega quando o tipo mudou (o cartao troca de grupo); renomear devolve o
    site_name novo pros campos da pagina. Sem JS: flash + redirect como antes."""
    if request.headers.get("X-Autosave") == "1":
        resposta = {"ok": ok, "message": mensagem}
        if ok and "#pontos-criados" in url:
            resposta["reload"] = True
        if site_name:
            resposta["site_name"] = site_name
        return resposta
    flash(mensagem, "success" if ok else "error")
    return redirect(url)


@app.route("/mapa-interpolado/editar", methods=["POST"])
@aba_required("mapa_interpolado")
def editar_ponto_virtual():
    site_name = request.form.get("site_name", "")
    estudo = _ponto_estudo_do_form(site_name)
    if not estudo and not models.get_virtual_farm(site_name):
        abort(404)
    nome = request.form.get("nome", "").strip()
    try:
        lat = float(request.form.get("lat", ""))
        lon = float(request.form.get("lon", ""))
        raio_km = float(request.form.get("raio_km", ""))
    except ValueError:
        return _resposta_ponto("Preencha nome, coordenadas e raio (números válidos) para editar o ponto estimado.", False, url_for("mapa_interpolado"))
    if not nome or raio_km <= 0:
        return _resposta_ponto("Nome obrigatório e o raio precisa ser maior que zero.", False, url_for("mapa_interpolado"))
    country_code = request.form.get("country_code", "BR")
    if country_code not in countries.COUNTRIES:
        country_code = countries.DEFAULT_COUNTRY
    # Grupo economico no Editar (pedido do Alan, 12/11/2026).
    tem_grupo = "grupo_economico" in request.form
    grupo = (request.form.get("grupo_economico") or "").strip()[:40] or None
    if not tem_grupo:
        grupo = estudo.get("grupo_economico") if estudo else _grupo_economico_da_fazenda(site_name)
    tipo = request.form.get("tipo", "estudo" if estudo else "doenca")
    if tipo not in ("doenca", "clima", "estudo"):
        tipo = "doenca"
    if estudo and tipo == "estudo":
        models.atualizar_ponto_estudo(estudo["id"], nome, lat, lon, raio_km, country_code, grupo)
        return _resposta_ponto(f"Estudo de viabilidade '{nome}' atualizado.", True, url_for("mapa_interpolado"))
    if estudo:
        # Estudo virando ponto de doenca/clima (pedido do Alan, 12/11/2026).
        try:
            models.create_virtual_farm(
                nome, lat, lon, raio_km, criado_por=current_user.username, country_code=country_code, tipo=tipo
            )
        except sqlite3.IntegrityError:
            return _resposta_ponto(f"Já existe um ponto estimado chamado '{nome}' -- escolha outro nome.", False, url_for("mapa_interpolado"))
        models.excluir_ponto_estudo(estudo["id"])
        novo = next((v["site_name"] for v in models.get_all_virtual_farms() if v["nome"] == nome), None)
        if novo and grupo:
            models.salvar_grupo_fazenda_dados(novo, grupo)
        return _resposta_ponto(f"'{nome}' virou ponto de {'só clima' if tipo == 'clima' else 'monitoramento de doenças'}.", True, url_for("mapa_interpolado") + "#pontos-criados")
    if tipo == "estudo":
        # Ponto de doenca/clima virando estudo: deixa de ser fazenda (sai de
        # todas as telas, envios e permissoes). Fazenda de cliente nao pode.
        if site_name in models.clientes_por_site():
            return _resposta_ponto("Essa fazenda pertence a um cliente -- desligue em Gerenciar Fazendas antes de virar estudo.", False, url_for("mapa_interpolado"))
        models.criar_ponto_estudo(nome, lat, lon, raio_km, country_code, criado_por=current_user.username,
                                  grupo_economico=grupo)
        models.delete_virtual_farm(site_name)
        _weather_cache.pop(site_name, None)
        return _resposta_ponto(f"'{nome}' virou estudo de viabilidade.", True, url_for("mapa_interpolado") + "#pontos-criados")
    try:
        models.update_virtual_farm(site_name, nome, lat, lon, raio_km, country_code=country_code, tipo=tipo)
    except sqlite3.IntegrityError:
        return _resposta_ponto(f"Já existe um ponto estimado chamado '{nome}' -- escolha outro nome.", False, url_for("mapa_interpolado"))
    # Mesmo motivo do pop em `save_weather_station_override` -- sem isso,
    # `_weather_cache` continuava servindo o clima da coordenada ANTIGA
    # por ate' `WEATHER_CACHE_TTL_SECONDS` (30min) depois de mover o ponto.
    _weather_cache.pop(site_name, None)
    if tem_grupo:
        novo_site = next((v["site_name"] for v in models.get_all_virtual_farms() if v["nome"] == nome), site_name)
        ponto_cad = _ponto_da_fazenda(novo_site)
        if ponto_cad:
            models.atualizar_dados_cadastro(ponto_cad["user_id"], grupo_economico=grupo)
        else:
            models.salvar_grupo_fazenda_dados(novo_site, grupo)
    novo_site = next((v["site_name"] for v in models.get_all_virtual_farms() if v["nome"] == nome), site_name)
    return _resposta_ponto(f"Ponto estimado '{nome}' atualizado.", True, url_for("mapa_interpolado"), site_name=novo_site)


@app.route("/mapa-interpolado/remover", methods=["POST"])
@aba_required("mapa_interpolado")
def remover_ponto_virtual():
    site_name = request.form.get("site_name", "")
    estudo = _ponto_estudo_do_form(site_name)
    if estudo:
        models.excluir_ponto_estudo(estudo["id"])
        flash("Estudo de viabilidade removido.", "success")
        return redirect(url_for("mapa_interpolado") + "#pontos-criados")
    if not models.get_virtual_farm(site_name):
        abort(404)
    models.delete_virtual_farm(site_name)
    flash("Ponto estimado removido.", "success")
    return redirect(url_for("mapa_interpolado"))


def _get_clima_virtual_farm_or_404(site_name):
    """Fazenda virtual do tipo 'clima' com esse site_name, ou aborta com
    404 -- usado pelas rotas de `/alertas-clima` pra garantir que ninguem
    manda WhatsApp/gera PDF de um ponto que nao e' 'clima' (ou nem existe)
    por essas rotas especificas."""
    vf = models.get_virtual_farm(site_name)
    if not vf or vf.get("tipo") != "clima":
        abort(404)
    return vf


@app.route("/alertas-clima")
@master_required
def alertas_clima():
    """Antiga aba Alertas Clima -- os pontos "so clima" agora ficam no fim
    da aba Recomendacoes (pedido do Alan, 18/10/2026)."""
    return redirect(url_for("recommendations_default") + "#pontos-clima")


def _pontos_clima():
    """Pontos "so clima" (ver `mapa_interpolado`/`create_virtual_farm`,
    tipo='clima') no fim da aba Recomendacoes -- clima atual, estacao
    oficial de referencia e envio manual. A agenda fica na aba Envios.
    So' usuario Master ve (ver `recommendations`)."""
    site_countries = models.get_all_site_countries()
    weather_overrides = models.get_all_weather_station_overrides()
    whatsapp_destinos_by_site = models.get_all_sites_whatsapp_recipients()
    coords = _weather_coords_all()
    desativadas = models.get_deactivated_site_names()

    pontos = []
    for vf in models.get_all_virtual_farms():
        if vf.get("tipo") != "clima":
            continue
        site = vf["site_name"]
        if site in desativadas:
            continue
        weather = _get_weather_for_site(site, coords)
        vento_dia = _rosa_ventos(site, [weather_forecast._agora_cuiaba().date().isoformat()])
        escolha = weather_overrides.get(site)
        _pais_code_clima = site_countries.get(site, countries.DEFAULT_COUNTRY)
        pontos.append({
            **vf,
            "country_code": _pais_code_clima,
            "pais_nome": countries.get_country(_pais_code_clima)["nome"],
            "estacoes_proximas": countries.estacoes_mais_proximas_global(vf["lat"], vf["lon"], _pais_code_clima, n=3),
            "estacao_selecionada": escolha["codigo"] if escolha else "",
            "estacao_pais": escolha["country_code"] if escolha else "",
            "whatsapp_destinos": len(whatsapp_destinos_by_site.get(site, [])),
            "weather": weather,
            "vento_dia": vento_dia,
            "whatsapp_text": _format_whatsapp_message(
                site, [], weather=weather, is_virtual=True, mostrar_secao_doencas=False,
                vento_dia=vento_dia, ponto_clima=True,
            ),
        })
    pontos.sort(key=lambda p: _ordem_fazenda(p["site_name"]))
    return pontos


@app.route("/alertas-clima/nota/save", methods=["POST"])
@master_required
def save_site_climate_note():
    site_name = request.form.get("site_name")
    _get_clima_virtual_farm_or_404(site_name)
    models.set_site_climate_note(site_name, request.form.get("nota", ""))
    return _save_response(f"Anotacao de '{_nome_exibicao(site_name)}' salva.", "recommendations_default")


SAFRA_LABELS = dict(models.SAFRAS)


@app.route("/recommendations")
@login_required
def recommendations_default():
    """Aba unica "Recomendacoes" do menu (antes uma por safra): abre na
    ultima safra vista nessa sessao."""
    safra = session.get("safra_recomendacoes")
    return redirect(url_for("recommendations", safra=safra if safra in SAFRA_LABELS else "safra1"))


@app.route("/recommendations/<safra>")
@login_required
def recommendations(safra):
    if safra not in SAFRA_LABELS:
        abort(404)
    session["safra_recomendacoes"] = safra
    _maybe_auto_refresh()  # silencioso -- nao avisa mais no topo da pagina, so acontece
    if current_user.is_admin:
        permitted = _sites_ativos_para_admin()  # admin ve todas as fazendas ativas
    else:
        permitted = set(models.get_user_permitted_site_names(int(current_user.id)))
        if not permitted:
            return render_template(
                "recommendations.html", sites_data=[], no_access=True,
                safra=safra, safra_label=SAFRA_LABELS[safra], safras=models.SAFRAS,
            )
    culturas_by_site = models.get_all_farm_culturas()
    raw_cards_by_site = _cards_by_site_all(permitted, _load_translations())
    cards_by_site = _filter_cards_by_cultura(
        raw_cards_by_site, culturas_by_site, models.get_doenca_culturas(), safra=safra
    )
    notes = models.get_all_recommendation_notes()
    coords = _weather_coords_all()
    _prefetch_weather(cards_by_site.keys(), coords)
    produtos_by_site = models.get_all_farm_produtos()
    plantio_by_site = models.get_all_farm_plantio()
    aplicacoes_by_site = models.get_all_farm_aplicacoes()
    virtual_names = models.virtual_farm_site_names()
    whatsapp_destinos_by_site = models.get_all_sites_whatsapp_recipients()
    sites_data = []
    for site, cards in cards_by_site.items():
        cultura_info = culturas_by_site.get((site, safra), {})
        diseases = _build_site_diseases(site, cards, notes, cultura=cultura_info.get("cultura") or "")
        weather = _get_weather_for_site(site, coords)
        for d in diseases:
            d["risco"] = _calc_risco_germinacao(d, weather)
            d["previsao_risco"] = _calc_previsao_risco_germinacao(d, weather)
        _com_nivel_acao(diseases)
        thumbnails = sorted(cards, key=lambda c: c["doenca"])
        existentes = produtos_by_site.get(site, {})
        # So' leitura -- a secao Folha e' editada na aba Manejos.
        produtos_folha = {
            tipo: [l for l in existentes.get((safra, "folha", tipo), []) if l.get("nome") or l.get("ingrediente_ativo")]
            for tipo in models.TIPOS_PRODUTO
        }
        dias_desde_atualizacao = None
        if cultura_info.get("updated_at"):
            try:
                dt = datetime.strptime(cultura_info["updated_at"], "%Y-%m-%d %H:%M:%S")
                dias_desde_atualizacao = (datetime.now() - dt).days
            except ValueError:
                pass
        # Data da leitura mais recente entre TODAS as doencas da fazenda
        # (nao so as que estao em Atencao/Perigo) -- senao some do
        # cabecalho quando a fazenda nao tem nenhum alerta no momento,
        # mesmo com leitura fresca.
        leitura_data = max((c["data"] for c in cards if c.get("data")), default=None)
        dias_sem_leitura = _dias_sem_leitura(raw_cards_by_site.get(site, []))
        nivel_dados = _nivel_dados_site(site, raw_cards_by_site.get(site, []))
        is_virtual = site in virtual_names
        # Estacao sem leitura ha muito tempo -- mesma regra de
        # `_send_site_whatsapp`: em vez de nao mostrar/enviar nada, o
        # preview (e o que realmente sera enviado) vira um relatorio SO'
        # de clima (diseases=[]), igual ao dos pontos da aba Alertas
        # Clima -- os cards de doenca na TELA continuam mostrando a
        # ultima leitura conhecida normalmente, so o WhatsApp que muda.
        # O risco CLIMATICO (so' clima x germinacao, nao depende do
        # sensor) ainda entra, mesmo bloqueado -- ver
        # `_riscos_climaticos_relevantes`.
        riscos_sem_alerta = _riscos_climaticos_sem_alerta(cards, weather, diseases, site, safra)
        if nivel_dados == "bloqueado":
            _acao_favorabilidade(riscos_sem_alerta, sem_leitura=True)
        riscos_climaticos = _riscos_climaticos_relevantes(cards, weather, site, safra, sem_leitura=True) if nivel_dados == "bloqueado" else riscos_sem_alerta
        whatsapp_text = _format_whatsapp_message(
            site, [] if nivel_dados == "bloqueado" else diseases, weather=weather,
            produtos=_farm_produtos_estoque(site, safra),
            is_virtual=is_virtual, cultura=cultura_info.get("cultura") or "",
            safra_label=SAFRA_LABELS[safra],
            plantio_linhas=plantio_by_site.get(site, {}).get(safra, []),
            aplicacoes_linhas=aplicacoes_by_site.get(site, {}).get(safra, []),
            leitura_bioscout=models.fmt_data_br(leitura_data),
            mostrar_secao_doencas=nivel_dados != "bloqueado",
            riscos_climaticos=riscos_climaticos,
        )
        plantio_linhas = [l for l in plantio_by_site.get(site, {}).get(safra, []) if any(l.values())]
        aplicacoes_linhas = [l for l in aplicacoes_by_site.get(site, {}).get(safra, []) if any(l.values())]
        # Doencas cadastradas a mao: sempre no quadro de risco pelo clima
        # (ver `_com_doencas_manuais`); sem germinacao, aviso pra preencher.
        riscos_tela = _com_doencas_manuais(site, safra, weather, riscos_sem_alerta)
        com_germinacao = {d["doenca_en"] for d in riscos_tela}
        manuais_sem_germinacao = [
            c["doenca"] for c in _doencas_manuais_do_site(site, safra) if c["doenca_en"] not in com_germinacao
        ]
        # Mesma organizacao do PDF "Monitoramento e Manejo" (pedido do Alan, 16/11/2026): 1. Entrar com aplicação,
        # 2. Acompanhar (com sintomas/objetivo do Guia de manejo), 3. Monitorar = quadro de favorabilidade.
        guias = _guias_relatorio()
        for d in diseases:
            d["guia"] = guias.get(d["doenca_en"]) or {}
            d["sintomas"] = export_pdf._frases(d["guia"].get("texto") or "") if (d["guia"].get("texto") or "").strip() else []
        por_acao = {chave: [d for d in diseases if (d.get("acao") or {}).get("chave") == chave]
                    for chave in ("preparar", "acompanhar", "monitorar")}
        monitorar = por_acao["monitorar"] + riscos_tela
        visita = [d for d in por_acao["preparar"] + por_acao["acompanhar"] if d["sintomas"] or d["guia"].get("objetivo")]
        for d in [r for r in riscos_tela if not r["doenca_en"].startswith("manual:")]:
            if len([v for v in visita if v.get("acao", {}).get("chave") == "monitorar"]) >= 2:
                break
            guia = guias.get(d["doenca_en"]) or {}
            if sum(1 for p in d.get("previsao_risco") or [] if p.get("risco") == "vermelho") >= 3 and \
                    ((guia.get("texto") or "").strip() or (guia.get("objetivo") or "").strip()):
                visita.append({**d, "guia": guia, "sintomas": export_pdf._frases(guia.get("texto") or "")})
        vento_dia = _rosa_ventos(site, [weather_forecast._agora_cuiaba().date().isoformat()])
        sites_data.append({
            "site": site, "nome_exibicao": _nome_exibicao(site), "diseases": diseases, "thumbnails": thumbnails,
            "por_acao": por_acao, "visita": visita,
            "janelas": [export_pdf._janela(d) for d in (weather or {}).get("previsao_5_dias") or []],
            "riscos_sem_alerta": monitorar,
            "manuais_sem_germinacao": manuais_sem_germinacao,
            "virtual": is_virtual,
            "weather": weather,
            "leitura_data": leitura_data,
            "produtos_folha": produtos_folha,
            "produtos_folha_por_data": models.produtos_por_data(produtos_folha),
            "cultura": cultura_info.get("cultura") or "",
            "dias_desde_atualizacao": dias_desde_atualizacao,
            "dias_sem_leitura": dias_sem_leitura,
            "nivel_dados": nivel_dados,
            "whatsapp_destinos": len(whatsapp_destinos_by_site.get(site, [])),
            "whatsapp_lista": [
                {"telefone": r["telefone"], "nome": r["username"]} for r in whatsapp_destinos_by_site.get(site, [])
            ],
            "whatsapp_text": whatsapp_text,
            "plantio_linhas": plantio_linhas,
            "aplicacoes_linhas": aplicacoes_linhas,
            "vento_dia": vento_dia,
            "vento_oposto": _NOME_DIRECAO_VENTO[_OPOSTO_VENTO[vento_dia["codigo"]]] if vento_dia else None,
        })
    sites_data.sort(key=lambda s: _ordem_fazenda(s["site"]))
    sites_data = _agrupar_por_grupo_economico(sites_data)
    any_whatsapp_configured = any(s["whatsapp_destinos"] > 0 for s in sites_data)
    return render_template(
        "recommendations.html", sites_data=sites_data, no_access=False,
        any_whatsapp_configured=any_whatsapp_configured,
        contatos_whatsapp=models.contatos_para_envio() if current_user.is_admin else [],
        pontos_clima=_pontos_clima() if current_user.is_master else [],
        safra=safra, safra_label=SAFRA_LABELS[safra], safras=models.SAFRAS,
    )


def _grupo_economico_da_fazenda(site):
    """Grupo economico da fazenda = o do cadastro que ela pertence (Gerenciar
    Clientes; pedido do Alan, 09/11/2026), ou ""."""
    dono = models.donos_das_fazendas_clientes().get(site)
    if not dono:
        # Fazenda sem cadastro: o grupo digitado em "Dados da fazenda" (09/11/2026).
        if getattr(g, "_fazendas_dados", None) is None:
            g._fazendas_dados = models.get_fazendas_dados()
        return ((g._fazendas_dados.get(site) or {}).get("grupo_economico") or "").strip()
    cadastros = g.setdefault("_grupo_por_dono", {})
    if dono not in cadastros:
        cadastros[dono] = ((models.get_cadastro_do_usuario(dono) or {}).get("grupo_economico") or "").strip()
    return cadastros[dono]


@app.template_global("nome_fazenda")
def _nome_fazenda_tela(site):
    """Nome de exibicao da fazenda nos templates (permissoes de usuario; pedido do Alan, 13/11/2026)."""
    return _nome_exibicao(site)


@app.template_global("nome_sem_grupo")
def _nome_sem_grupo(site):
    """Nome de exibicao sem o "<grupo> - " da frente (subordinados na aba
    Usuarios; pedido do Alan, 10/11/2026)."""
    nome = _nome_exibicao(site)
    grupo = _grupo_economico_da_fazenda(site)
    if grupo and nome.lower().startswith(grupo.lower() + " - "):
        return nome[len(grupo) + 3:]
    return nome


def _agrupar_por_grupo_economico(sites_data):
    """Recomendacoes (pedido do Alan, 09/11/2026): fazendas do mesmo grupo
    economico (2 ou mais) ficam juntas, numa caixa "Grupo X" no lugar da 1a
    delas (a lista ja' vem por plano). Cada fazenda do grupo ganha `grupo`
    e a 1a/ultima `grupo_inicio`/`grupo_fim` (o template abre/fecha a caixa)."""
    por_grupo = {}
    for sg in sites_data:
        nome = _grupo_economico_da_fazenda(sg["site"])
        if nome:
            por_grupo.setdefault(nome.lower(), []).append(sg)
    grupos = {k: v for k, v in por_grupo.items() if len(v) > 1}
    saida, vistos = [], set()
    for i, sg in enumerate(sites_data):
        chave = _grupo_economico_da_fazenda(sg["site"]).lower()
        if chave not in grupos:
            saida.append(sg)
            continue
        if chave in vistos:
            continue
        vistos.add(chave)
        membros = grupos[chave]
        destinos = {}
        for m in membros:
            for d in m["whatsapp_lista"]:
                destinos.setdefault(d["telefone"], d)
        info = {"id": f"g{i}", "nome": _grupo_economico_da_fazenda(membros[0]["site"]),
                "sites": [m["site"] for m in membros], "whatsapp_lista": list(destinos.values()),
                "texto": _juntar_relatorios([m["whatsapp_text"] for m in membros])}
        for j, m in enumerate(membros):
            m["grupo"] = info
            m["grupo_inicio"] = j == 0
            m["grupo_fim"] = j == len(membros) - 1
        saida.extend(membros)
    return saida


def _juntar_relatorios(textos):
    """Varios relatorios numa mensagem so' (grupo economico em Recomendacoes e "Todas as fazendas" do app): o topo
    (RELATÓRIO... / data) e o rodape uma vez; no meio, o bloco de cada fazenda (que comeca pelo nome) separado por ━━."""
    topo = _cabecalho_relatorio_cliente()
    linhas, com_rodape = list(topo), False
    for texto in textos:
        partes = texto.split("\n")
        if partes[1:1 + len(topo)] == topo:
            partes = partes[:1] + partes[1 + len(topo):]
        if partes[-len(_RODAPE_TEXTO):] == _RODAPE_TEXTO:
            partes, com_rodape = partes[:-len(_RODAPE_TEXTO)], True
        linhas += [_SEP_RELATORIO] + partes
    return "\n".join(linhas + (_RODAPE_TEXTO if com_rodape else []))


def _safra_or_default(form):
    safra = form.get("safra", "safra1")
    return safra if safra in SAFRA_LABELS else "safra1"


def _save_response(message, endpoint=None, ok=True, extra=None, **redirect_kwargs):
    """Resposta padrao de toda rota de salvar: se veio do salvamento
    automatico (header X-Autosave, ver base.html), devolve JSON pro
    JS mostrar o status sem recarregar a pagina; senao (JS desabilitado,
    ou chamada direta) cai no flash + redirect classico de sempre."""
    if request.headers.get("X-Autosave") == "1":
        return {"ok": ok, "message": message, **(extra or {})}
    flash(message, "success" if ok else "error")
    return redirect(url_for(endpoint, **redirect_kwargs)) if endpoint else redirect(request.referrer or _inicio_equipe())


@app.route("/recommendations/pdf/<path:site_name>")
@login_required
def recommendation_pdf(site_name):
    """PDF com o mesmo conteudo do relatorio de WhatsApp (clima, cultura,
    doencas em Atencao/Perigo, produtos ja disponiveis) mais as datas de
    plantio e de pulverizacao daquela safra (aba Fazendas) -- pra
    encaminhar por email/impressao em vez de copiar texto. Estacao sem
    leitura ha muito tempo -- mesma regra de `_send_site_whatsapp`: o PDF
    vira SO' de clima (diseases=[]), igual ao dos pontos da aba Alertas
    Clima, em vez de mostrar doenca com dado velho demais pra confiar."""
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.args)
    translations = _load_translations()
    raw_cards = _resolve_site_cards(site_name, translations)
    culturas_by_site = models.get_all_farm_culturas()
    cultura = _cultura_label(site_name, safra, culturas_by_site)
    bloqueado = _nivel_dados_site(site_name, raw_cards) == "bloqueado"
    coords = _weather_coords_all()
    weather = _get_weather_for_site(site_name, coords)
    riscos_climaticos = []
    if bloqueado:
        diseases = []
        riscos_climaticos = _riscos_climaticos_relevantes(raw_cards, weather, site_name, safra, sem_leitura=True)
    else:
        cards_by_site = _filter_cards_by_cultura(
            {site_name: raw_cards}, culturas_by_site, models.get_doenca_culturas(), safra=safra
        )
        notes = models.get_all_recommendation_notes()
        diseases = _build_site_diseases(site_name, cards_by_site.get(site_name, []), notes, cultura=cultura)
    for d in diseases:
        d["risco"] = _calc_risco_germinacao(d, weather)
        d["previsao_risco"] = _calc_previsao_risco_germinacao(d, weather)
    _com_nivel_acao(diseases)
    if not bloqueado:
        riscos_climaticos = _riscos_climaticos_sem_alerta(cards_by_site.get(site_name, []), weather, diseases, site_name, safra)
    produtos = _farm_produtos_estoque(site_name, safra)
    leitura_bioscout = models.fmt_data_br(max((c["data"] for c in raw_cards), default=None))
    _, filename, pdf_bytes = _build_site_pdf(
        site_name, diseases, weather, produtos, cultura, safra, leitura_bioscout=leitura_bioscout,
        mostrar_secao_doencas=not bloqueado, riscos_climaticos=riscos_climaticos,
    )
    return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.route("/fazendas")
@login_required
def fazendas():
    virtual_names = models.virtual_farm_site_names()
    # Fazenda desativada some daqui tambem -- reativar so' na tela
    # Fazendas ocultas (pedido do Alan, 18/10/2026).
    desativadas = models.get_deactivated_site_names()
    # Ponto "so clima" (aba Alertas Clima) nao aparece aqui -- nao tem
    # doenca/produtos/plantio/aplicacoes pra anotar (o titulo da pagina e'
    # literalmente "Anotacoes de Safra"), e ja tem tela propria dedicada
    # pra configurar tudo que ele precisa (estacao de referencia, agenda
    # de WhatsApp). Pedido explicito do usuario.
    virtual_clima_names = {vf["site_name"] for vf in models.get_all_virtual_farms() if vf.get("tipo") == "clima"}
    registros_campo, doencas_campo = _registros_campo_por_site()
    # Catalogo de produtos/variedades pra autocompletar (Produtos,
    # Aplicacoes, Plantio -- cresce sozinho a cada save, ver
    # models._catalogar_produto/_catalogar_variedade) -- buscado uma
    # unica vez, compartilhado entre todas as fazendas da pagina (pedido
    # explicito do usuario: catalogo unico, nao por fazenda).
    catalogo_produtos = models.get_all_catalogo_produtos()
    catalogo_variedades = models.get_all_catalogo_variedades()
    if current_user.is_admin:
        sites = sorted((set(read_sites()) | virtual_names) - virtual_clima_names - desativadas, key=_ordem_fazenda)
    else:
        sites = sorted(set(models.get_user_permitted_site_names(int(current_user.id))) - virtual_clima_names, key=_ordem_fazenda)
        if not sites:
            return render_template(
                "fazendas.html", sites_data=[], no_access=True,
                catalogo_produtos=catalogo_produtos, catalogo_variedades=catalogo_variedades,
            )

    produtos_by_site = models.get_all_farm_produtos(em_linha=False)
    plantio_by_site = models.get_all_farm_plantio()
    aplicacoes_by_site = models.get_all_farm_aplicacoes(em_linha=False)
    espacamento_by_site = models.get_all_farm_espacamento_plantio()
    coords = _coords_all()
    overrides = models.get_all_weather_station_overrides()
    site_countries = models.get_all_site_countries()
    grades = [
        ("ts", "TS (Tratamento de Sementes)"),
        ("sulco", "Sulco (aplicação no sulco de plantio)"),
        ("folha", "Programação de Fungicidas/BioFungicidas"),
    ]
    culturas_by_site = models.get_all_farm_culturas()
    doenca_culturas = models.get_doenca_culturas()
    translations = _load_translations()
    notes = models.get_all_recommendation_notes()
    notas_padrao = _fungicida_notas_cached()

    # Estacao mais proxima de TODAS as fazendas, calculada em LOTE (uma
    # unica busca de catalogo por pais, nao um pool de threads por
    # fazenda -- bug de performance real, ver
    # `countries.estacoes_mais_proximas_global_lote`).
    sites_com_coords = [s for s in sites if coords.get(s)]
    pontos = [(*coords[s], site_countries.get(s, countries.DEFAULT_COUNTRY)) for s in sites_com_coords]
    resultados_lote = countries.estacoes_mais_proximas_global_lote(pontos, n=3) if pontos else []
    estacoes_proximas_por_site = dict(zip(sites_com_coords, resultados_lote))

    sites_data = []
    sinal_por_site = _sinal_das_fazendas(sites)
    for site in sites:
        existentes = produtos_by_site.get(site, {})
        plantio_existente = plantio_by_site.get(site, {})
        aplicacoes_existente = aplicacoes_by_site.get(site, {})
        safras_data = []
        for safra, safra_label in models.SAFRAS:
            secoes = []
            for momento, momento_label in grades:
                caixas = _caixas_de_produtos(existentes, safra, momento)
                caixas.append({"data": "", "data_texto": False, "talhao": "", "quimicos": "", "biologicos": ""})
                secoes.append({"momento": momento, "titulo": momento_label, "caixas": caixas})

            plantio_linhas = list(plantio_existente.get(safra, []))
            # So' de exibicao -- um <input type="date"> fica em branco pra
            # qualquer valor que nao seja ISO, entao uma data antiga salva
            # em outro formato (ex. "10/09/2025") precisa ser normalizada
            # aqui pra' aparecer certa no seletor. O banco NAO e' reescrito
            # -- dado novo ja' sai ISO direto do proprio input nativo.
            for linha in plantio_linhas:
                linha["data_plantio"] = models.parse_data_flexivel(linha["data_plantio"]) or ""
            plantio_min = max(1, len(plantio_linhas) + 1)
            while len(plantio_linhas) < plantio_min:
                plantio_linhas.append({"data_plantio": "", "talhao": "", "variedade": "", "ciclo_dias": ""})

            aplicacoes_linhas = list(aplicacoes_existente.get(safra, []))
            for linha in aplicacoes_linhas:
                # Texto livre (pedido do Alan, 05/12/2026): "25DAP" fica como foi digitado; data vira dd/mm/aaaa.
                iso = models.parse_data_flexivel(linha["data_aplicacao"])
                if iso:
                    linha["data_aplicacao"] = f"{iso[8:10]}/{iso[5:7]}/{iso[0:4]}"
            aplicacoes_min = max(1, len(aplicacoes_linhas) + 1)
            while len(aplicacoes_linhas) < aplicacoes_min:
                aplicacoes_linhas.append({"data_aplicacao": "", "talhao": "", "fungicidas_quimicos": "", "fungicidas_biologicos": ""})

            safras_data.append({
                "safra": safra, "titulo": safra_label, "secoes": secoes,
                "cultura": culturas_by_site.get((site, safra), {}).get("cultura") or "",
                "plantio": plantio_linhas, "aplicacoes": aplicacoes_linhas,
                "espacamento": espacamento_by_site.get((site, safra)) or "",
            })
        country_code = site_countries.get(site, countries.DEFAULT_COUNTRY)
        # Ja calculado em lote acima (mistura todo provedor cadastrado,
        # nao so' o do pais da propria fazenda -- deixa escolher a
        # estacao de referencia realmente mais perto, mesmo que seja de
        # outro pais, fazenda perto de fronteira por exemplo).
        estacoes_proximas = estacoes_proximas_por_site.get(site, [])
        escolha = overrides.get(site)
        sites_data.append({
            "registros_campo": registros_campo.get(site, []),
            "site": site, "nome_exibicao": _nome_exibicao(site), "safras": safras_data,
            "anotacoes": _anotacoes_da_fazenda(
                site, {s["cultura"] for s in safras_data}, translations, doenca_culturas, notes, notas_padrao,
            ),
            "virtual": site in virtual_names,
            "estacoes_proximas": estacoes_proximas,
            "estacao_selecionada": escolha["codigo"] if escolha else "",
            "estacao_pais": escolha["country_code"] if escolha else "",
            "country_code": country_code,
            "ativo": site not in desativadas,
            "sinal_celular": sinal_por_site.get(site),
        })

    return render_template(
        "fazendas.html", sites_data=sites_data, no_access=False, doencas_campo=doencas_campo,
        abrir_campo=request.args.get("campo"),
        culturas_ativas=models.get_culturas_ativas(),
        countries=countries.COUNTRIES,
        catalogo_produtos=catalogo_produtos, catalogo_variedades=catalogo_variedades,
    )


def _registros_campo_por_site():
    """Registros de campo ({site: [registro + nome da doenca]}) e as doencas que podem ser registradas (as do Brasil
    em Doenças e Culturas, [(en, nome)])."""
    traducoes = models.get_all_disease_translations()
    nomes = {en: (traducoes.get(en) or {}).get("nome_pt") or en for en in _fito_doencas_brasil()}
    por_site = {}
    for r in models.fito_registros_campo():
        r["nome_doenca"] = nomes.get(r["doenca_en"]) or (traducoes.get(r["doenca_en"]) or {}).get("nome_pt") or r["doenca_en"]
        por_site.setdefault(r["site_name"], []).append(r)
    return por_site, sorted(nomes.items(), key=lambda x: _chave_alfabetica(x[1]))


def _pode_editar_fazenda(site_name):
    return current_user.is_admin or site_name in set(models.get_user_permitted_site_names(int(current_user.id)))


@app.route("/fazendas/registro-campo", methods=["POST"])
@login_required
def registro_campo_criar():
    """Registro de campo (pedido do Alan, 10/12/2026): o que foi visto na lavoura -- data, doenca, se apareceu,
    severidade, talhao, estadio. Base pra validar o motor da Inteligência."""
    f = request.form
    site = f.get("site_name") or ""
    if not _pode_editar_fazenda(site):
        abort(403)
    _por_site, doencas = _registros_campo_por_site()
    doenca = f.get("doenca_en")
    data = models.parse_data_flexivel(f.get("data") or "")
    erro = None
    if doenca not in dict(doencas):
        erro = "Escolha a doença."
    elif not data or data > _hoje_cuiaba().isoformat():
        erro = "Data inválida (não pode ser depois de hoje)."
    elif f.get("presente") not in ("0", "1"):
        erro = "Diga se a doença apareceu."
    severidade = None
    if not erro and (f.get("severidade") or "").strip():
        try:
            severidade = float(f.get("severidade").replace(",", "."))
            if not 0 <= severidade <= 100:
                raise ValueError
        except ValueError:
            erro = "Severidade: use um número de 0 a 100 (%)."
    if erro:
        flash(erro, "warning")
    else:
        models.fito_criar_registro_campo(
            site, doenca, data, f.get("presente") == "1", talhao=(f.get("talhao") or "").strip()[:60],
            severidade=severidade, estadio=(f.get("estadio") or "").strip()[:30],
            observacao=(f.get("observacao") or "").strip()[:300], por=current_user.username)
        flash("Registro de campo gravado.", "success")
    return redirect(url_for("fazendas", campo=site))


@app.route("/fazendas/registro-campo/<int:registro_id>/excluir", methods=["POST"])
@login_required
def registro_campo_excluir(registro_id):
    r = models.fito_registro_campo(registro_id)
    if not r:
        abort(404)
    if not _pode_editar_fazenda(r["site_name"]):
        abort(403)
    models.fito_excluir_registro_campo(registro_id)
    flash("Registro de campo excluído.", "success")
    return redirect(url_for("fazendas", campo=r["site_name"]))


def _get_ndvi_preview(site_name):
    """Devolve a pre-visualizacao pendente desse site (dict) ou None -- se
    tiver expirado (`NDVI_PREVIEW_TTL_SECONDS`), remove do cache e devolve
    None tambem, como se nunca tivesse existido."""
    entrada = _ndvi_preview_cache.get(site_name)
    if not entrada:
        return None
    timestamp, dados = entrada
    if time.time() - timestamp > NDVI_PREVIEW_TTL_SECONDS:
        _ndvi_preview_cache.pop(site_name, None)
        return None
    return dados


@app.route("/ndvi")
@aba_required("ndvi")
def ndvi():
    virtual_names = models.virtual_farm_site_names()
    if current_user.is_admin:
        sites = sorted((set(read_sites()) | virtual_names) - models.get_deactivated_site_names(), key=_ordem_fazenda)
    else:
        sites = sorted(models.get_user_permitted_site_names(int(current_user.id)), key=_ordem_fazenda)
        if not sites:
            return render_template("ndvi.html", sites_data=[], no_access=True, credenciais_ok=True)

    cars_by_site = models.get_all_farm_ndvi_cars()
    coords = _coords_all()
    sites_data = [
        {
            "site": site,
            "nome_exibicao": _nome_exibicao(site),
            "cars": cars_by_site.get(site, []),
            "coords": coords.get(site),
            "historico": models.get_farm_ndvi_historico(site),
            "preview": _get_ndvi_preview(site),
            # Quem recebe o NDVI e' marcado na aba Envios (`toggle_ndvi_ativo`).
            "ndvi_destinatarios": [
                {"telefone": telefone, "rotulo": rotulo}
                for telefone, rotulo in _site_whatsapp_destinations(site)
                if telefone in ativos
            ],
        }
        for site in sites
        for ativos in [models.get_ndvi_ativos(site)]
    ]
    return render_template(
        "ndvi.html", sites_data=sites_data, no_access=False, opcoes_nuvens=NDVI_OPCOES_NUVENS,
        nuvens_padrao=ndvi_service.COBERTURA_NUVENS_MAXIMA,
        credenciais_ok=ndvi_service.credenciais_configuradas(),
        hoje=datetime.now(timezone.utc).date().isoformat(),
    )


def _checar_acesso_site(site_name):
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)


@app.route("/ndvi/agendamento/save", methods=["POST"])
@aba_required("envios")
def save_ndvi_agendamento():
    """Ativa/desativa o envio automatico de NDVI dessa fazenda (data de
    inicio + frequencia semanal/quinzenal/mensal -- ver
    `app._run_scheduled_ndvi_sends`). Frequencia vazia (opcao
    "Desativado" no seletor) apaga o agendamento."""
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    frequencia = request.form.get("frequencia", "").strip()
    if frequencia:
        data_texto = request.form.get("data_inicio", "").strip()
        try:
            data_inicio = datetime.strptime(data_texto, "%Y-%m-%d").date()
        except ValueError:
            return _save_response("Data de inicio invalida.", "whatsapp_gerenciamento", ok=False)
        hora_texto = request.form.get("hora", "")
        hora = int(hora_texto) if hora_texto.isdigit() and 0 <= int(hora_texto) <= 23 else None
        models.set_ndvi_agendamento(site_name, data_inicio, frequencia, hora=hora)
        mensagem = f"Envio automatico de NDVI de '{_nome_exibicao(site_name)}' ativado ({frequencia}, a partir de {data_inicio.strftime('%d/%m/%Y')})."
    else:
        models.set_ndvi_agendamento(site_name, None, "")
        mensagem = f"Envio automatico de NDVI de '{_nome_exibicao(site_name)}' desativado."
    return _save_response(mensagem, "whatsapp_gerenciamento")


@app.route("/whatsapp")
@aba_required("envios")
def whatsapp_gerenciamento():
    """Programação de Envios (pedido do Alan, 26/11/2026 -- sem WhatsApp): horario geral da copia no Google Drive,
    o que vai de cada fazenda pelo plano dela (Planos e Valores), a pasta do cliente e o ultimo envio; embaixo, a
    busca automatica da imagem NDVI de cada fazenda com CAR (a imagem nova vai pro Drive)."""
    if current_user.is_admin:
        sites_set = (set(read_sites()) | models.virtual_farm_site_names()) - models.get_deactivated_site_names()
    else:
        sites_set = set(models.get_user_permitted_site_names(int(current_user.id)))
        if not sites_set:
            return render_template("whatsapp_gerenciamento.html", fazendas=[], no_access=True)
    clima = {vf["site_name"] for vf in models.get_all_virtual_farms() if vf.get("tipo") == "clima"}
    try:
        por_fazenda = json.loads(models.get_setting("gdrive_por_fazenda") or "{}")
    except ValueError:
        por_fazenda = {}
    cars_by_site = models.get_all_farm_ndvi_cars()
    agendas_ndvi = models.get_all_ndvi_agendamentos()
    nuvens_ndvi = models.get_ndvi_nuvens()
    fazendas = []
    for site in sorted(sites_set - clima, key=_ordem_fazenda):
        fazendas.append({
            "site": site, "nome_exibicao": _nome_exibicao(site), "arquivos": _arquivos_drive_da_fazenda(site),
            "cliente": _cliente_drive_da_fazenda(site), "ultimo": por_fazenda.get(site),
            "tem_car": bool(cars_by_site.get(site)), "ndvi": agendas_ndvi.get(site), "ndvi_nuvens": nuvens_ndvi.get(site),
        })
    return render_template(
        "whatsapp_gerenciamento.html", fazendas=fazendas, no_access=False, hora_drive=_hora_google_drive(),
        drive_conectado=_google_drive_conectado(), hoje=datetime.now(timezone.utc).date().isoformat(),
        opcoes_nuvens=NDVI_OPCOES_NUVENS, nuvens_padrao_auto=NDVI_AGENDAMENTO_COBERTURA_MAXIMA,
        pasta_drive=google_drive.PASTA_RAIZ,
    )


@app.route("/envios/hora-drive", methods=["POST"])
@master_required
def salvar_hora_drive():
    try:
        hora = int(request.form.get("hora", ""))
    except ValueError:
        hora = -1
    if not 0 <= hora <= 23:
        return _save_response("Horário inválido (0 a 23).", "whatsapp_gerenciamento", ok=False)
    models.set_setting("gdrive_hora", str(hora))
    return _save_response(f"Envio para o Google Drive todo dia às {hora}:00.", "whatsapp_gerenciamento")


@app.route("/ndvi/car/save", methods=["POST"])
@aba_required("ndvi")
def save_ndvi_car():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    arquivo = request.files.get("kml_file")
    nome = request.form.get("nome", "").strip()
    try:
        if arquivo and arquivo.filename:
            conteudo = arquivo.read()
            if arquivo.filename.lower().endswith(".zip"):
                aneis = ndvi_service.parse_shapefile_zip(conteudo)
            else:
                aneis = ndvi_service.parse_kml_poligono(conteudo.decode("utf-8", errors="replace"))
            nome = nome or arquivo.filename
        else:
            aneis = ndvi_service.parse_kml_poligono(request.form.get("kml_texto", ""))
    except ValueError as exc:
        return _save_response(f"Nao foi possivel salvar o CAR de '{_nome_exibicao(site_name)}': {exc}", "ndvi", ok=False)
    nome = nome or f"CAR {len(models.get_farm_ndvi_cars(site_name)) + 1}"
    # Sempre grava KML de verdade (mesmo quando a origem foi um shapefile),
    # pra `pre_visualizar_ndvi` ter so' um formato pra reler do banco.
    # NAO substitui os CAR ja anexados -- cada chamada acrescenta mais um
    # (uma fazenda pode ter varios CAR, ex. propriedades vizinhas
    # arrendadas juntas; o NDVI gerado combina o poligono de todos).
    models.add_farm_ndvi_car(site_name, nome, ndvi_service.aneis_para_kml(aneis))
    return _save_response(f"CAR '{nome}' anexado a '{_nome_exibicao(site_name)}' -- agora e' so' clicar em \"Pre-visualizar\".", "ndvi")


@app.route("/ndvi/car/renomear", methods=["POST"])
@aba_required("ndvi")
def renomear_ndvi_car():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    car_id = request.form.get("car_id", type=int)
    nome = request.form.get("nome", "").strip()
    if car_id is None:
        abort(400)
    if not nome:
        return _save_response("O nome do CAR não pode ficar vazio.", "ndvi", ok=False)
    if not models.renomear_farm_ndvi_car(car_id, site_name, nome[:120]):
        abort(404)
    return _save_response(f"CAR renomeado para '{nome[:120]}'.", "ndvi")


@app.route("/ndvi/car/usar", methods=["POST"])
@aba_required("ndvi")
def usar_ndvi_car():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    car_id = request.form.get("car_id", type=int)
    if car_id is None:
        abort(400)
    usar = "1" in request.form.getlist("usar")
    if not models.set_farm_ndvi_car_usar(car_id, site_name, usar):
        abort(404)
    return _save_response("CAR vai entrar no NDVI." if usar else "CAR fora do NDVI.", "ndvi")


def _recortar_car(aneis_car, pontos):
    """Area desenhada (pontos [[lon, lat], ...]) dentro do contorno do CAR -> aneis do recorte."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    if len(pontos) < 3:
        raise ValueError("Marque pelo menos 3 pontos no mapa.")
    desenho = Polygon(pontos).buffer(0)
    car = unary_union([Polygon(a).buffer(0) for a in aneis_car if len(a) >= 3])
    recorte = desenho.intersection(car)
    partes = [g for g in getattr(recorte, "geoms", [recorte]) if g.geom_type == "Polygon" and not g.is_empty]
    if not partes:
        raise ValueError("A área desenhada não cai dentro do contorno do CAR.")
    return [[[round(x, 7), round(y, 7)] for x, y in p.exterior.coords] for p in partes]


@app.route("/ndvi/car/<int:car_id>/recortar", methods=["POST"])
@aba_required("ndvi")
def recortar_ndvi_car(car_id):
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    car = models.get_farm_ndvi_car(car_id, site_name)
    if not car:
        abort(404)
    try:
        pontos = [[float(lon), float(lat)] for lon, lat in json.loads(request.form.get("pontos") or "[]")]
        aneis = _recortar_car(ndvi_service.parse_kml_poligono(car["kml"]), pontos)
    except (ValueError, TypeError) as exc:
        return _save_response(f"Não foi possível recortar: {exc}", "ndvi", ok=False)
    nome = (request.form.get("nome") or "").strip()[:120] or f"Recorte - {car['nome']}"[:120]
    novo_id = models.add_farm_ndvi_car(site_name, nome, ndvi_service.aneis_para_kml(aneis))
    # O recorte passa a ser o que gera a imagem; o CAR grande fica guardado, desmarcado.
    models.set_farm_ndvi_car_usar(car_id, site_name, False)
    return _save_response(f"Recorte '{nome}' salvo -- ele é que vai gerar o NDVI.", "ndvi", extra={"car_id": novo_id})


@app.route("/ndvi/car/<int:car_id>/contorno")
@aba_required("ndvi")
def contorno_ndvi_car(car_id):
    site_name = request.args.get("site_name")
    _checar_acesso_site(site_name)
    car = models.get_farm_ndvi_car(car_id, site_name)
    if not car:
        abort(404)
    try:
        aneis = ndvi_service.parse_kml_poligono(car["kml"])
    except ValueError:
        aneis = []
    return {"nome": car["nome"], "aneis": aneis}


@app.route("/ndvi/car/<int:car_id>/kml")
@aba_required("ndvi")
def baixar_ndvi_car(car_id):
    site_name = request.args.get("site_name")
    _checar_acesso_site(site_name)
    car = models.get_farm_ndvi_car(car_id, site_name)
    if not car:
        abort(404)
    base = car["nome"].rsplit(".", 1)[0] if car["nome"].lower().endswith((".zip", ".kml")) else car["nome"]
    nome = _nome_arquivo("CAR", "kml", base)
    return Response(car["kml"], mimetype="application/vnd.google-earth.kml+xml",
                    headers={"Content-Disposition": f"attachment; filename=\"{nome}\""})


@app.route("/ndvi/car/delete", methods=["POST"])
@aba_required("ndvi")
def delete_ndvi_car():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    car_id = request.form.get("car_id", type=int)
    if car_id is None:
        abort(400)
    models.delete_farm_ndvi_car(car_id, site_name)
    return _save_response(f"CAR removido de '{_nome_exibicao(site_name)}'.", "ndvi")


# Nome por extenso (pt-BR) de cada uma das 8 direcoes bucketadas em
# `data_reader._DIRECOES_VENTO` -- so' pro quadro desenhado na imagem
# NDVI (`ndvi_service.desenhar_informacoes`), que mostra o nome completo
# em vez da abreviacao (pedido explicito do usuario).
_OPOSTO_VENTO = {"N": "S", "NE": "SW", "E": "W", "SE": "NW", "S": "N", "SW": "NE", "W": "E", "NW": "SE"}
_NOME_DIRECAO_VENTO = {
    "N": "Norte", "NE": "Nordeste", "E": "Leste", "SE": "Sudeste",
    "S": "Sul", "SW": "Sudoeste", "W": "Oeste", "NW": "Noroeste",
}


def _contagem_vento(site_name, dias):
    """Quantas leituras horarias de `dias` ("YYYY-MM-DD") vieram de cada
    uma das 8 direcoes ({N: n, NE: n, ...}) -- mesma conta e mesma fonte
    da rosa dos ventos da aba Graficos. Fazenda sem device (virtual): a
    leitura Open-Meteo guardada da coordenada dela. None sem dado."""
    device = data_reader.read_site_device_ids().get(site_name)
    if device:
        # Mesma fonte da rosa da aba Graficos: estacao oficial / estacao
        # de referencia da fazenda (clima nunca vem do BioScout).
        lookup = _completar_clima_horario({}, {site_name: device}, [site_name], dias)
        contagem = data_reader.contar_direcoes_vento(lookup, [device], dias)
        return contagem if any(contagem.values()) else None
    latlon = _coords_all().get(site_name)
    if latlon:
        por_dia = weather_forecast.get_historico_por_dia(latlon[0], latlon[1], min(dias), max(dias))
        contagem = data_reader.contar_direcoes_vento({("om", d): h for d, h in por_dia.items()}, ["om"], dias)
        if any(contagem.values()):
            return contagem
    return None


def _rosa_ventos(site_name, dias):
    """{"codigo", "nome", "percentuais"} da direcao predominante + % de
    cada direcao (rosa dos ventos da tela/PDF de Recomendacoes)."""
    contagem = _contagem_vento(site_name, dias)
    if not contagem:
        return None
    total = sum(contagem.values())
    codigo = max(contagem, key=contagem.get)
    return {
        "codigo": codigo, "nome": _NOME_DIRECAO_VENTO[codigo],
        "percentuais": {d: round(n / total * 100, 1) for d, n in contagem.items()},
    }


def _chuva_vento_ultimos_30_dias(site_name, data_final):
    """Chuva acumulada (mm) e direcao de vento predominante (nome por
    extenso, ver `_NOME_DIRECAO_VENTO`) nos 30 dias ATE `data_final`
    (inclusive) -- pras linhas desenhadas na imagem NDVI (ver
    `ndvi_service.desenhar_informacoes`).

    Preferencia 1: fazenda com device BioScout -- clima de fonte externa
    da fazenda (estacao oficial / estacao de referencia, mesma fonte do
    Relatorio Diario/aba Graficos, ver `_completar_clima_horario`).

    Preferencia 2 (fazenda virtual/estimada, ou fazenda real sem leitura
    na janela -- sem device proprio pra' consultar): media das 3
    estacoes oficiais mais proximas da coordenada da fazenda
    (`countries.estacoes_mais_proximas_global`, mesmo catalogo usado
    pelo seletor de "estacao de referencia" da aba Fazendas), buscando o
    HISTORICO real (nao previsao -- endpoint diferente, sem o limite de
    "so' 1 dia pra tras" de `get_weather_forecast`) de cada uma via
    `weather_forecast.get_historico_por_dia`. Chuva de cada estacao e'
    somada nos 30 dias, depois tirada a media aritmetica entre as 3;
    vento de todas as estacoes/dias entra junto em
    `data_reader.contar_direcoes_vento` (mesma agregacao ja usada pra
    combinar mais de uma estacao no grafico de vento da aba Graficos).

    Devolve (None, None) se nenhuma das duas fontes tiver dado nenhum
    (sem device E sem estacao oficial perto o suficiente, ou rede fora
    do ar), pra' `desenhar_informacoes` simplesmente omitir essas linhas
    em vez de mostrar dado inventado."""
    dias_janela = [(data_final - timedelta(days=i)).isoformat() for i in range(30)]

    device = data_reader.read_site_device_ids().get(site_name)
    if device:
        hourly_lookup = _completar_clima_horario({}, {site_name: device}, [site_name], dias_janela)
        horas = [h for dia in dias_janela for h in hourly_lookup.get((device, dia), [])]
        if horas:
            chuva_acumulada = round(sum(h.get("chuva") or 0 for h in horas), 1)
            contagem = data_reader.contar_direcoes_vento(hourly_lookup, [device], dias_janela)
            codigo_vento = max(contagem, key=contagem.get) if any(contagem.values()) else None
            return chuva_acumulada, _NOME_DIRECAO_VENTO.get(codigo_vento, codigo_vento)

    latlon = _coords_all().get(site_name)
    if not latlon:
        return None, None
    site_country = models.get_site_country(site_name)
    estacoes = countries.estacoes_mais_proximas_global(*latlon, site_country, n=3)
    if not estacoes:
        return None, None

    desde = (data_final - timedelta(days=29)).isoformat()
    ate = data_final.isoformat()
    hourly_lookup_estacoes = {}
    chuvas_por_estacao = []
    chaves_estacoes = []
    for estacao in estacoes:
        por_dia = weather_forecast.get_historico_por_dia(estacao["lat"], estacao["lon"], desde, ate)
        if not por_dia:
            continue
        chave = estacao["codigo"]
        chaves_estacoes.append(chave)
        todas_horas = [h for horas_dia in por_dia.values() for h in horas_dia]
        chuvas_por_estacao.append(sum(h.get("chuva") or 0 for h in todas_horas if h.get("chuva") is not None))
        for dia, horas_dia in por_dia.items():
            hourly_lookup_estacoes[(chave, dia)] = horas_dia
    if not chuvas_por_estacao:
        return None, None

    chuva_acumulada = round(sum(chuvas_por_estacao) / len(chuvas_por_estacao), 1)
    contagem = data_reader.contar_direcoes_vento(hourly_lookup_estacoes, chaves_estacoes, dias_janela)
    codigo_vento = max(contagem, key=contagem.get) if any(contagem.values()) else None
    vento_predominante = _NOME_DIRECAO_VENTO.get(codigo_vento, codigo_vento)
    return chuva_acumulada, vento_predominante


@app.route("/ndvi/pre_visualizar", methods=["POST"])
@aba_required("ndvi")
def pre_visualizar_ndvi():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    cars_kml = models.get_farm_ndvi_cars_kml(site_name)
    if not cars_kml:
        return _save_response(f"'{_nome_exibicao(site_name)}' ainda nao tem nenhum CAR cadastrado.", "ndvi", ok=False)

    data_texto = request.form.get("data_alvo", "").strip()
    data_alvo = None
    if data_texto:
        try:
            data_alvo = datetime.strptime(data_texto, "%Y-%m-%d").date()
        except ValueError:
            return _save_response(f"Data invalida: '{data_texto}'.", "ndvi", ok=False)
        if data_alvo > datetime.now(timezone.utc).date():
            return _save_response("Nao e' possivel gerar NDVI de uma data no futuro.", "ndvi", ok=False)

    try:
        # Um item por CAR anexado (NAO junta os aneis de todos os CAR numa
        # lista so' antes de mandar pra `buscar_ndvi` -- ela precisa saber
        # onde um CAR termina e outro comeca, pra corrigir/filtrar ruido
        # de digitalizacao de cada CAR separadamente antes de combinar
        # tudo, ver `ndvi_service.geometria_combinada`).
        lista_de_aneis_por_car = [ndvi_service.parse_kml_poligono(kml) for kml in cars_kml]
    except ValueError as exc:
        return _save_response(f"Contorno de '{_nome_exibicao(site_name)}' invalido: {exc}", "ndvi", ok=False)
    # Limite de nuvens do Pre-visualizar = o escolhido na tela, so' pra essa busca (nao grava: o limite gravado e'
    # o do envio automatico, que fica em Programacao de Envios -- pedido do Alan, 23/11/2026).
    nuvens_tela = (request.form.get("nuvens") or "").strip()
    cobertura = int(nuvens_tela) if nuvens_tela.isdigit() and int(nuvens_tela) in NDVI_OPCOES_NUVENS else None
    resultado, erro = ndvi_service.buscar_ndvi(lista_de_aneis_por_car, data_alvo=data_alvo, cobertura_maxima=cobertura)
    if erro:
        return _save_response(f"Nao foi possivel gerar o NDVI de '{_nome_exibicao(site_name)}': {erro}", "ndvi", ok=False)
    chuva_acumulada, vento_predominante = _chuva_vento_ultimos_30_dias(site_name, resultado["data"])
    resultado["imagem"] = ndvi_service.desenhar_informacoes(
        resultado["imagem"], resultado["data"],
        chuva_acumulada_mm=chuva_acumulada, vento_predominante=vento_predominante,
    )
    resultado["versao"] = int(time.time())  # vai na URL da imagem: o navegador nao reaproveita a pre-visualizacao anterior
    _ndvi_preview_cache[site_name] = (time.time(), resultado)
    mensagem = f"Pre-visualizacao de '{_nome_exibicao(site_name)}' pronta (cena de {resultado['data'].strftime('%d/%m/%Y')}"
    if resultado["cobertura_nuvens"] is not None:
        mensagem += f", {resultado['cobertura_nuvens']:.0f}% de nuvens"
    mensagem += ") -- confira antes de salvar na galeria."
    return _save_response(mensagem, "ndvi")


@app.route("/ndvi/pre_visualizar/imagem/<path:site_name>")
@aba_required("ndvi")
def imagem_ndvi_preview(site_name):
    _checar_acesso_site(site_name)
    preview = _get_ndvi_preview(site_name)
    if not preview:
        abort(404)
    resposta = send_file(io.BytesIO(preview["imagem"]), mimetype="image/png")
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.route("/ndvi/pre_visualizar/confirmar", methods=["POST"])
@aba_required("ndvi")
def confirmar_ndvi_preview():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    preview = _get_ndvi_preview(site_name)
    if not preview:
        return _save_response("Essa pre-visualizacao expirou -- gere de novo.", "ndvi", ok=False)
    thumbnail = ndvi_service.gerar_thumbnail(preview["imagem"])
    models.add_farm_ndvi_historico(
        site_name, preview["data"].isoformat(), preview["imagem"], preview["cobertura_nuvens"], thumbnail
    )
    models.save_farm_ndvi_image(site_name, preview["imagem"])
    _ndvi_preview_cache.pop(site_name, None)
    return _save_response(f"NDVI de '{_nome_exibicao(site_name)}' salvo na galeria.", "ndvi")


@app.route("/ndvi/pre_visualizar/descartar", methods=["POST"])
@aba_required("ndvi")
def descartar_ndvi_preview():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    _ndvi_preview_cache.pop(site_name, None)
    return _save_response(f"Pre-visualizacao de '{_nome_exibicao(site_name)}' descartada.", "ndvi")


@app.route("/ndvi/imagem/<path:site_name>")
@aba_required("ndvi")
def imagem_ndvi(site_name):
    _checar_acesso_site(site_name)
    imagem = models.get_farm_ndvi_image(site_name)
    if not imagem:
        abort(404)
    return send_file(io.BytesIO(imagem), mimetype="image/png")


@app.route("/ndvi/imagem_historico/<int:historico_id>/<path:site_name>")
@aba_required("ndvi")
def imagem_ndvi_historico(historico_id, site_name):
    """Imagem de um item do historico -- unico por historico_id e nunca
    muda depois de salva, entao pode ficar em cache local por muito tempo
    (evita rebaixar tudo de novo so' de reabrir a galeria)."""
    _checar_acesso_site(site_name)
    imagem = models.get_farm_ndvi_historico_imagem(historico_id, site_name)
    if not imagem:
        abort(404)
    resp = send_file(io.BytesIO(imagem), mimetype="image/png")
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


@app.route("/ndvi/imagem_historico_thumb/<int:historico_id>/<path:site_name>")
@aba_required("ndvi")
def imagem_ndvi_historico_thumb(historico_id, site_name):
    """Miniatura (ver `ndvi_service.gerar_thumbnail`) usada na galeria --
    bem mais leve que a imagem completa (que so' e' baixada quando o
    usuario abre `ver_ndvi_historico` pra dar zoom)."""
    _checar_acesso_site(site_name)
    thumbnail, mimetype = models.get_farm_ndvi_historico_thumbnail(historico_id, site_name)
    if not thumbnail:
        abort(404)
    resp = send_file(io.BytesIO(thumbnail), mimetype=mimetype)
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


@app.route("/ndvi/ver/<int:historico_id>/<path:site_name>")
@aba_required("ndvi")
def ver_ndvi_historico(historico_id, site_name):
    _checar_acesso_site(site_name)
    item = models.get_farm_ndvi_historico_item(historico_id, site_name)
    if not item:
        abort(404)
    return render_template(
        "ndvi_visualizar.html", site_name=site_name, nome_exibicao=_nome_exibicao(site_name), item=item
    )


@app.route("/ndvi/historico/delete", methods=["POST"])
@aba_required("ndvi")
def delete_ndvi_historico():
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    historico_id = request.form.get("historico_id", type=int)
    if historico_id is None:
        abort(400)
    models.delete_farm_ndvi_historico_item(historico_id, site_name)
    return _save_response(f"Imagem removida da galeria de '{_nome_exibicao(site_name)}'.", "ndvi")


@app.route("/ndvi/nuvens", methods=["POST"])
@aba_required("envios")
def salvar_ndvi_nuvens():
    """% maximo de nuvens do envio AUTOMATICO do NDVI (Programacao de Envios; pedido do Alan,
    23/11/2026 -- o Pre-visualizar da aba NDVI usa so' o valor da tela). Vazio = padrao."""
    site_name = request.form.get("site_name")
    _checar_acesso_site(site_name)
    valor = (request.form.get("nuvens") or "").strip()
    if valor and (not valor.isdigit() or int(valor) not in NDVI_OPCOES_NUVENS):
        return _save_response("Valor de nuvens inválido.", "whatsapp_gerenciamento", ok=False)
    models.set_ndvi_nuvens(site_name, int(valor) if valor else None)
    return _save_response(f"Nuvens do NDVI automático de '{_nome_exibicao(site_name)}' salvas.", "whatsapp_gerenciamento")


@app.route("/ndvi/debug/<path:site_name>")
@aba_required("ndvi")
def debug_ndvi(site_name):
    """Diagnostico temporario -- a Copernicus rejeita poligono
    auto-intersectante sem dizer quais vertices sao o problema, entao essa
    rota mostra o numero de aneis/pontos e se cada um se auto-intersecta,
    pra achar a causa real sem precisar adivinhar."""
    if not current_user.is_admin:
        abort(403)
    cars_kml = models.get_farm_ndvi_cars_kml(site_name)
    if not cars_kml:
        return {"erro": "sem CAR cadastrado"}
    lista_de_aneis_por_car = [ndvi_service.parse_kml_poligono(kml) for kml in cars_kml]
    aneis = [anel for grupo in lista_de_aneis_por_car for anel in grupo]
    resposta = {
        "site": site_name,
        "n_aneis": len(aneis),
        "aneis": [
            {"indice": i, "pontos": len(anel), "auto_intersecta": ndvi_service.anel_auto_intersecta(anel)}
            for i, anel in enumerate(aneis)
        ],
    }
    try:
        geometria = ndvi_service.geometria_combinada(lista_de_aneis_por_car)
        resposta["apos_correcao"] = ndvi_service.resumo_geometria(geometria)
    except ValueError as exc:
        resposta["apos_correcao_erro"] = str(exc)
    return resposta


@app.route("/recommendations/cultura/save", methods=["POST"])
@login_required
def save_farm_cultura():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.form)
    cultura = request.form.get("cultura", "")
    if cultura and cultura != CULTURA_TODOS and cultura not in models.get_culturas_ativas():
        abort(400)
    models.set_farm_cultura(site_name, safra, cultura)
    nome_exibicao = _nome_exibicao(site_name)
    if cultura == CULTURA_TODOS:
        message = f"'{nome_exibicao}' na {SAFRA_LABELS[safra]} passa a mostrar todas as doencas cadastradas, sem filtro de cultura."
    elif cultura:
        message = (
            f"Cultura de '{nome_exibicao}' na {SAFRA_LABELS[safra]} definida como {cultura} -- "
            "essa aba passa a mostrar so doencas dessa cultura."
        )
    else:
        message = f"'{nome_exibicao}' na {SAFRA_LABELS[safra]} sem cultura definida -- nenhuma doenca aparece ate escolher uma cultura ou 'Todos'."
    return _save_response(message, "recommendations", safra=safra)


@app.route("/fazendas/estacao-clima/save", methods=["POST"])
@master_required
def save_weather_station_override():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    # O valor vem como "PAIS:codigo" (ver fazendas.html) -- o pais aqui e'
    # o do PROVEDOR da estacao escolhida (pode ser diferente do pais da
    # propria fazenda, ver `countries.estacoes_mais_proximas_global`), nao
    # o da fazenda. "" (radio "coordenada da propria fazenda") continua
    # limpando a escolha manual, como antes.
    if "estacao_codigo" not in request.form:
        # Nenhuma opcao marcada (ex.: estacao salva fora da lista do
        # momento) -- nao apaga a escolha ja' feita.
        return _save_response("Nenhuma estacao escolhida -- nada foi alterado.", "fazendas")
    raw = request.form.get("estacao_codigo", "")
    if ":" in raw:
        country_code, estacao_codigo = raw.split(":", 1)
    else:
        country_code, estacao_codigo = countries.DEFAULT_COUNTRY, raw
    models.set_weather_station_override(site_name, estacao_codigo, country_code)
    # Sem isso, `_weather_cache` continuava com o clima da coordenada
    # ANTIGA por ate' `WEATHER_CACHE_TTL_SECONDS` (30min) -- a troca so'
    # valia na proxima vez que o cache expirasse sozinho.
    _weather_cache.pop(site_name, None)
    nome_exibicao = _nome_exibicao(site_name)
    if estacao_codigo:
        message = f"Previsao de '{nome_exibicao}' agora usa a estacao {estacao_codigo} como referencia."
    else:
        message = f"Previsao de '{nome_exibicao}' volta a usar a coordenada da propria fazenda."
    return _save_response(message, "fazendas")


@app.route("/fazendas/pais/save", methods=["POST"])
@master_required
def save_site_country():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    country_code = request.form.get("country_code", "")
    if country_code not in countries.COUNTRIES:
        return _save_response(f"Pais invalido: '{country_code}'.", "fazendas", ok=False)
    models.set_site_country(site_name, country_code)
    nome_pais = countries.get_country(country_code)["nome"]
    return _save_response(f"'{_nome_exibicao(site_name)}' marcada como {nome_pais}.", "fazendas")


@app.route("/fazendas/ativo/save", methods=["POST"])
@admin_required
def save_site_ativo():
    """Ativa/desativa uma fazenda real ou ponto virtual (qualquer tipo,
    inclusive 'so clima') -- desativada some de TODAS as outras telas
    (Painel, Mapa, Graficos, Recomendacoes, NDVI, Envios, Alertas Clima,
    Exportar, telas de permissao). O toggle fica em Manejos (fazenda
    real e ponto virtual tipo 'doenca') e em Mapa Interpolado > Pontos
    Criados (todo ponto virtual, ja que 'so clima' nao aparece em
    Manejos) -- de onde vier o POST, e' pra la' que volta (`request.referrer`).
    Existe porque fazenda REAL vem do CSV sincronizado
    (`_ensure_sites_synced`/`models.sync_sites`, que so' ADICIONA linha
    nova e nunca remove) -- um DELETE de verdade nao resolveria, ela
    voltaria sozinha na proxima sincronizacao."""
    site_name = request.form.get("site_name")
    ativo = request.form.get("ativo") == "1"
    models.set_site_ativo(site_name, ativo)
    if ativo:
        msg = f"'{_nome_exibicao(site_name)}' reativada -- volta a aparecer em todas as telas."
    else:
        msg = f"'{_nome_exibicao(site_name)}' oculta -- deixa de aparecer no site (Mapa, Gráficos, Recomendações, Mapas de NDVI, Programação de Envios). Pra reativar: Configurações > Gerenciar Fazendas Ocultas."
    return _save_response(msg)


@app.template_global()
def grupo_da_fazenda(site):
    return _grupo_economico_da_fazenda(site)


@app.template_global()
def grupos_economicos():
    """Nomes de grupo ja' usados (sugestao do campo Grupo em Manejos)."""
    if getattr(g, "_grupos_economicos", None) is None:
        g._grupos_economicos = models.grupos_economicos()
    return g._grupos_economicos


@app.route("/fazendas/nome/save", methods=["POST"])
@master_required
def save_site_display_name():
    """Nome de exibicao de qualquer fazenda -- so' muda como ela aparece
    no site inteiro (Painel, Mapa, Manejo, WhatsApp, PDF, Graficos, ver
    `_nome_exibicao`). Fazenda REAL (vinda do BioScout): so' um apelido
    (`site_display_names`), o site_name (chave de casamento com o CSV
    do BioScout) nunca muda. Fazenda virtual/estimada: esse EH o nome de
    verdade (`virtual_farms.nome`) -- salvar aqui e' equivalente a editar
    em Mapa Interpolado > Pontos Criados (mesmo `update_virtual_farm`,
    preservando coordenada/raio/pais/tipo atuais), entao o site_name
    dela muda junto (segue o mesmo padrao de sempre -- ver
    `models._virtual_farm_site_name`); a pagina recarrega sozinha depois
    (`data-autosave-reload`) e mostra a fazenda com o site_name novo."""
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    nome_exibicao = request.form.get("nome_exibicao", "")
    vf = models.get_virtual_farm(site_name)
    if vf:
        nome = nome_exibicao.strip()
        if not nome:
            return _save_response("Nome nao pode ficar vazio pra fazenda virtual/estimada.", "fazendas", ok=False)
        country_code = models.get_all_site_countries().get(site_name, countries.DEFAULT_COUNTRY)
        try:
            models.update_virtual_farm(
                site_name, nome, vf["lat"], vf["lon"], vf["raio_km"],
                country_code=country_code, tipo=vf.get("tipo") or "doenca",
            )
        except sqlite3.IntegrityError:
            return _save_response(f"Ja existe um ponto estimado chamado '{nome}' -- escolha outro nome.", "fazendas", ok=False)
        # Mesmo motivo do pop em `editar_ponto_virtual` -- sem isso,
        # `_weather_cache` continuava servindo o clima da coordenada
        # antiga pelo site_name ANTIGO (que muda junto do nome).
        _weather_cache.pop(site_name, None)
        novo_site = next((v["site_name"] for v in models.get_all_virtual_farms() if v["nome"] == nome), site_name)
        return _save_response(f"Nome de '{nome}' salvo.", "fazendas", extra={"site_name": novo_site})
    nome_padrao = site_name.split(" - ", 1)[1] if " - " in site_name else site_name
    if nome_exibicao.strip() == nome_padrao:
        nome_exibicao = ""  # igual ao nome padrao -- nao guarda escolha manual a toa
    models.set_site_display_name(site_name, nome_exibicao)
    novo_nome = _nome_exibicao(site_name)
    return _save_response(f"Nome de exibicao atualizado para '{novo_nome}'.", "fazendas")


def _caixas_de_produtos(existentes, safra, momento):
    """Boxes de TS/Sulco/Folha em Manejos (pedido do Alan, 12/11/2026): cada
    box = data, talhao, fungicidas quimicos e biologicos (igual Aplicacoes).
    Linha antiga (sem `caixa`) vira uma box sozinha; data que nao e' data
    (anotacao livre antiga) fica num campo de texto pra nao se perder."""
    linhas = []
    for tipo in models.TIPOS_PRODUTO:
        for r in existentes.get((safra, momento, tipo), []):
            linhas.append((r, tipo))
    caixas, por_chave = [], {}
    for r, tipo in sorted(linhas, key=lambda x: (x[0].get("caixa") is None, x[0].get("caixa") or 0, x[0].get("id") or 0)):
        chave = ("c", r["caixa"]) if r.get("caixa") is not None else ("id", r.get("id"))
        cx = por_chave.get(chave)
        if cx is None:
            data = r["data_anotacao"]
            iso = models.parse_data_flexivel(data) if data else ""
            if iso and re.fullmatch(r"\d{4}-\d{2}-\d{2}", data.strip()):
                data = f"{iso[8:10]}/{iso[5:7]}/{iso[0:4]}"
            cx = {"data": data or "", "talhao": r.get("talhao") or "",
                  "quimicos": "", "biologicos": ""}
            por_chave[chave] = cx
            caixas.append(cx)
        campo = "quimicos" if tipo == "quimico" else "biologicos"
        nome = r["nome"]
        if r.get("caixa") is None and r["ingrediente_ativo"] and r["ingrediente_ativo"].lower() not in nome.lower():
            nome = f"{nome} ({r['ingrediente_ativo']})" if nome else r["ingrediente_ativo"]
        cx[campo] = ", ".join(x for x in (cx[campo], nome) if x)
    return caixas


@app.route("/fazendas/save", methods=["POST"])
@login_required
def save_farm_produtos():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.form)
    for momento in models.MOMENTOS:
        if f"cx_data_{momento}" in request.form:  # boxes (12/11/2026)
            f = request.form
            models.set_farm_produtos_caixas(site_name, safra, momento, list(zip(
                f.getlist(f"cx_data_{momento}"), f.getlist(f"cx_talhao_{momento}"),
                f.getlist(f"cx_quimicos_{momento}"), f.getlist(f"cx_biologicos_{momento}"))))
            continue
        for tipo in models.TIPOS_PRODUTO:
            if f"data_{momento}_{tipo}" not in request.form:
                continue  # autosave manda so' a secao editada -- nao apagar as outras
            datas = request.form.getlist(f"data_{momento}_{tipo}")
            nomes = request.form.getlist(f"nome_{momento}_{tipo}")
            ativos = request.form.getlist(f"ia_{momento}_{tipo}")
            linhas = list(zip(datas, nomes, ativos))
            models.set_farm_produtos(site_name, safra, momento, tipo, linhas)
    return _save_response(f"Produtos de '{_nome_exibicao(site_name)}' ({SAFRA_LABELS[safra]}) salvos.", "fazendas")


@app.route("/fazendas/plantio/save", methods=["POST"])
@login_required
def save_farm_plantio():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.form)
    datas = request.form.getlist("data_plantio")
    talhoes = request.form.getlist("talhao")
    variedades = request.form.getlist("variedade")
    ciclos = request.form.getlist("ciclo_dias")
    linhas = list(zip(datas, talhoes, variedades, ciclos))
    models.set_farm_plantio(site_name, safra, linhas)
    return _save_response(f"Dados de plantio de '{_nome_exibicao(site_name)}' ({SAFRA_LABELS[safra]}) salvos.", "fazendas")


@app.route("/fazendas/espacamento/save", methods=["POST"])
@login_required
def save_farm_espacamento():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.form)
    espacamento = request.form.get("espacamento", "")
    models.set_farm_espacamento_plantio(site_name, safra, espacamento)
    return _save_response(f"Espacamento de plantio de '{_nome_exibicao(site_name)}' ({SAFRA_LABELS[safra]}) salvo.", "fazendas")


@app.route("/fazendas/aplicacoes/save", methods=["POST"])
@login_required
def save_farm_aplicacoes():
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.form)
    datas = request.form.getlist("data_aplicacao")
    talhoes = request.form.getlist("talhao")
    quimicos = request.form.getlist("fungicidas_quimicos")
    biologicos = request.form.getlist("fungicidas_biologicos")
    linhas = list(zip(datas, talhoes, quimicos, biologicos))
    models.set_farm_aplicacoes(site_name, safra, linhas)
    return _save_response(f"Dados de aplicacoes de '{_nome_exibicao(site_name)}' ({SAFRA_LABELS[safra]}) salvos.", "fazendas")


@app.route("/recommendations/produtos-folha/save", methods=["POST"])
@login_required
def save_produtos_folha():
    """Caixa "Folha (aplicacao foliar)" da aba Manejo -- escreve direto
    em momento="folha" (a MESMA secao Folha da aba Fazendas, ver
    `save_farm_produtos`), so' que restrita a esse unico momento: nunca
    chama `models.set_farm_produtos` pra' 'ts'/'sulco' (ficariam
    apagados, ja que esse form nao tem campos desses momentos pra'
    reenviar)."""
    site_name = request.form.get("site_name")
    if not current_user.is_admin:
        allowed = set(models.get_user_permitted_site_names(int(current_user.id)))
        if site_name not in allowed:
            abort(403)
    safra = _safra_or_default(request.form)
    for tipo in models.TIPOS_PRODUTO:
        datas = request.form.getlist(f"data_{tipo}")
        nomes = request.form.getlist(f"nome_{tipo}")
        ativos = request.form.getlist(f"ia_{tipo}")
        linhas = list(zip(datas, nomes, ativos))
        models.set_farm_produtos(site_name, safra, "folha", tipo, linhas)
    return _save_response(f"Produtos (Folha) de '{_nome_exibicao(site_name)}' salvos.", "recommendations", safra=safra)


@app.route("/recommendations/save", methods=["POST"])
@login_required
def save_recommendations():
    if current_user.is_admin:
        allowed_sites = None
    else:
        allowed_sites = set(models.get_user_permitted_site_names(int(current_user.id)))

    sites = request.form.getlist("site")
    doencas = request.form.getlist("doenca")
    notas = request.form.getlist("nota")
    notas_padrao = request.form.getlist("nota_padrao")
    for i, (site, doenca, nota) in enumerate(zip(sites, doencas, notas)):
        if allowed_sites is not None and site not in allowed_sites:
            continue  # usuario nao tem permissao para essa fazenda -- ignora
        nota = nota.strip()
        if i < len(notas_padrao) and nota == notas_padrao[i].strip():
            # Igual a anotacao padrao da Biblioteca (veio pre-preenchida) --
            # nao vira anotacao propria, continua acompanhando a Biblioteca.
            nota = ""
        models.save_recommendation_note(site, doenca, nota)
    return _save_response("Anotacoes salvas.", "recommendations", safra=_safra_or_default(request.form))


# Fazendas sempre listadas por plano (pedido do Alan, 09/11/2026):
# Inteligencia, Avancado, (Basico), Essencial e, por ultimo, sem plano.
_ORDEM_PLANOS = {"inteligência": 0, "avançado": 1, "básico": 2, "essencial": 3}


def _ordem_do_plano(site):
    nome = _plano_da_fazenda(site)["nome"]
    return _ORDEM_PLANOS.get(nome.strip().lower(), 2) if nome else 4


def _ordem_fazenda(site):
    """Chave de ordenacao de fazenda/estacao em toda tela (pedido do Alan,
    18/10/2026; o plano veio na frente em 09/11/2026): 0) plano
    (`_ordem_do_plano`); 1) pais -- Brasil sempre primeiro, depois os outros em
    ordem alfabetica; 2) nome exibido em ordem alfabetica, sem diferenca de
    acento. (3, tempo sem sinal, entra so' onde ha' esse dado -- ver
    `dashboard`/`fazendas_ocultas`.)"""
    paises = getattr(g, "_ordem_paises", None)
    if paises is None:
        paises = g._ordem_paises = models.get_all_site_countries()
    codigo = paises.get(site, countries.DEFAULT_COUNTRY)
    return (
        _ordem_do_plano(site),
        codigo != countries.DEFAULT_COUNTRY,
        _chave_alfabetica(countries.get_country(codigo)["nome"]),
        _chave_alfabetica(_nome_exibicao(site)),
    )


def _chave_alfabetica(texto):
    """Chave de ordenacao ignorando acento (ordem por codepoint do Python
    colocaria "Mancha", "Míldio", "Requeima" fora de ordem alfabetica de
    verdade -- letra acentuada tem codepoint bem maior que as sem acento,
    entao "Míldio" iria parar depois de "Zebra" em vez de perto de "Mancha").
    So' usada como chave de comparacao -- o texto exibido continua com
    acento normal."""
    sem_acento = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return sem_acento.lower()


def _parse_float_or_none(valor):
    valor = (valor or "").strip().replace(",", ".")
    if not valor:
        return None
    try:
        return float(valor)
    except ValueError:
        return None


def _pais_de_cada_doenca(info, paises_por_doenca):
    """Pais de origem de cada doenca (pedido do Alan, 12/11/2026): o das fazendas
    onde o BioScout leu a doenca (pais da fazenda; sem escolha, pela coordenada);
    sem leitura = paises marcados; sem pais = Brasil. Doenca lida e sem pais
    marcado ganha os da leitura. Devolve (pais_da_doenca(en), ordem_pais(pais)) --
    mesma regra em Doenças/Culturas e Fungicidas."""
    nome_brasil = _chave_alfabetica(countries.get_country("BR")["nome"])
    pais_por_site = models.get_all_site_countries()
    coords = _coords_all()
    nome_pais = {cod: dados["nome"] for cod, dados in countries.COUNTRIES.items()}

    def _pais_do_site(site):
        if site in pais_por_site:
            return pais_por_site[site]
        c = coords.get(site)
        return (countries.detectar_pais_por_coordenada(*c) if c else None) or countries.DEFAULT_COUNTRY

    paises_lidos = {en: {nome_pais.get(_pais_do_site(site), _pais_do_site(site)) for site in sites}
                    for en, sites in data_reader.sites_por_doenca().items()}
    slots_paises = {_chave_alfabetica(p): p for p in models.get_paises_doenca_slots() if p}
    for en, paises_en in paises_lidos.items():
        if en in info and not paises_por_doenca.get(en):
            marcar = [slots_paises[_chave_alfabetica(p)] for p in paises_en if _chave_alfabetica(p) in slots_paises]
            if marcar:  # so' preenche quem ainda nao tem pais marcado
                models.set_doenca_paises(en, marcar)
                paises_por_doenca[en] = set(marcar)

    def _pais_da_doenca(en):
        paises = paises_lidos.get(en) or paises_por_doenca.get(en) or set()
        if not paises or any(_chave_alfabetica(p) == nome_brasil for p in paises):  # sem pais = Brasil
            return countries.get_country("BR")["nome"]
        return sorted(paises, key=_chave_alfabetica)[0]

    def _ordem_pais(pais):
        return (0, "") if _chave_alfabetica(pais) == nome_brasil else (1, _chave_alfabetica(pais))

    return _pais_da_doenca, _ordem_pais


@app.route("/admin/doencas", methods=["GET", "POST"])
@aba_required("doencas")
def admin_doencas():
    if request.method == "POST":
        if request.form.get("form_id") == "matriz_culturas":
            # Nome das 12 culturas agora e' editado direto no cabecalho
            # desta matriz (antiga aba separada "Nome Culturas", removida
            # -- `models.set_culturas` migra sozinho toda marcacao/
            # registro ja feito quando e' so' um renomeio, nao uma
            # cultura nova de verdade).
            nomes_slots = [request.form.get(f"cultura_nome__{i}", "").strip() for i in range(12)]
            genuinamente_novos = models.set_culturas(nomes_slots)
            # Tipo de cada cultura (pedido do Alan, 08/11/2026) -- liga com o cadastro.
            models.set_grupos_culturas([
                (request.form.get(f"cultura_grupo__{i}") if request.form.get(f"cultura_grupo__{i}") in GRUPOS_CULTURA else "")
                if nomes_slots[i] else "" for i in range(12)])
            for nome in genuinamente_novos:
                # Cultura nova de verdade (slot vazio antes): bloqueia ela
                # de saida em todo quimico ja cadastrado -- ninguem
                # pesquisou registro pra ela ainda (mesmo raciocinio de
                # antes, so' que agora so' dispara pra slot GENUINAMENTE
                # novo, nao pra um renomeio).
                models.bloquear_cultura_nova_em_todos_quimicos(nome)

            doenca_ens = request.form.getlist("doenca_en")
            for idx, doenca_en in enumerate(doenca_ens):
                slots_marcados = request.form.getlist(f"culturas__{idx}")
                culturas_marcadas = []
                for slot_str in slots_marcados:
                    try:
                        slot = int(slot_str)
                    except ValueError:
                        continue
                    if 0 <= slot < len(nomes_slots) and nomes_slots[slot]:
                        culturas_marcadas.append(nomes_slots[slot])
                models.set_doenca_culturas(doenca_en, culturas_marcadas)
            return _save_response("Matriz doenca x cultura atualizada.", "admin_doencas")

        if request.form.get("form_id") == "matriz_paises":
            # Nome dos 12 paises agora e' editavel direto no cabecalho
            # desta matriz -- mesmo padrao de `matriz_culturas`, pra
            # poder cadastrar um pais fora do registro `countries.py`
            # (fora da America do Sul) so' pra marcar doenca, sem
            # depender de fronteira/estacao de verdade.
            nomes_slots = [request.form.get(f"pais_nome__{i}", "").strip() for i in range(12)]
            models.set_paises_doenca_slots(nomes_slots)

            doenca_ens = request.form.getlist("doenca_en")
            for idx, doenca_en in enumerate(doenca_ens):
                slots_marcados = request.form.getlist(f"paises__{idx}")
                paises_marcados = []
                for slot_str in slots_marcados:
                    try:
                        slot = int(slot_str)
                    except ValueError:
                        continue
                    if 0 <= slot < len(nomes_slots) and nomes_slots[slot]:
                        paises_marcados.append(nomes_slots[slot])
                models.set_doenca_paises(doenca_en, paises_marcados)
            return _save_response("Matriz doenca x pais atualizada.", "admin_doencas")

        display_names = request.form.getlist("display_name_en")
        nomes_pt = request.form.getlist("nome_pt")
        nomes_cientificos = request.form.getlist("nome_cientifico")
        temp_mins = request.form.getlist("germ_temp_min")
        temp_maxs = request.form.getlist("germ_temp_max")
        ur_mins = request.form.getlist("germ_ur_min")
        molhamentos = request.form.getlist("germ_molhamento_horas")
        info_atual = models.get_all_disease_info()
        culturas_ativas = set(models.get_culturas_ativas())
        # Nome repetido de outra doenca nao vale (o nome e' a chave das anotacoes).
        usados = {(d.get("nome_pt") or "").strip().lower(): en for en, d in info_atual.items()}
        repetido = None
        for idx, (display_name_en, nome_pt, nome_cientifico) in enumerate(
            zip(display_names, nomes_pt, nomes_cientificos)
        ):
            nome_pt = " ".join(nome_pt.split())[:80]
            if not nome_pt:
                continue
            if usados.get(nome_pt.lower(), display_name_en) != display_name_en:
                repetido = nome_pt
                nome_pt = (info_atual.get(display_name_en) or {}).get("nome_pt") or nome_pt
            usados[nome_pt.lower()] = display_name_en
            models.save_disease_translation(display_name_en, nome_pt, nome_cientifico.strip())
            models.set_doenca_culturas(
                display_name_en, [c for c in request.form.getlist(f"culturas_card__{idx}") if c in culturas_ativas],
            )
            if request.form.get(f"estados_presente__{idx}"):
                models.set_doenca_estados(display_name_en, [u for u in request.form.getlist(f"estados_card__{idx}") if u in UFS_BR])
            # germ_agua_livre_inibe (chuva atrapalha, caso do oidio) nao tem
            # mais campo no formulario -- e' propriedade fixa do fungo, nao
            # algo pra editar aqui; preserva o valor ja salvo (aplicado pelo
            # botao de pesquisa) em vez de zerar a cada autosave.
            agua_livre_inibe = info_atual.get(display_name_en, {}).get("germ_agua_livre_inibe", False)
            models.save_disease_germ_limits(
                display_name_en,
                _parse_float_or_none(temp_mins[idx]) if idx < len(temp_mins) else None,
                _parse_float_or_none(temp_maxs[idx]) if idx < len(temp_maxs) else None,
                _parse_float_or_none(ur_mins[idx]) if idx < len(ur_mins) else None,
                _parse_float_or_none(molhamentos[idx]) if idx < len(molhamentos) else None,
                agua_livre_inibe,
            )
        if repetido:
            return _save_response(f"Já existe outra doença chamada '{repetido}' -- escolha outro nome.", "admin_doencas", ok=False)
        return _save_response("Nomes de doencas atualizados.", "admin_doencas")

    _load_translations()  # garante linhas novas + nome cientifico pre-preenchido
    info = models.get_all_disease_info()
    doenca_culturas = models.get_doenca_culturas()
    # Ordem (pedido do Alan, 11/11/2026): doencas do Brasil (ou sem pais marcado) primeiro,
    # depois as de outros paises, cada parte em ordem alfabetica do nome; doenca que
    # entrou ha' menos de DIAS_DOENCA_NOVA dias fica destacada em azul escuro.
    paises_por_doenca = models.get_doenca_paises()
    nome_brasil = _chave_alfabetica(countries.get_country("BR")["nome"])
    criadas = models.doencas_criadas_em()
    limite_nova = (datetime.strptime(models._agora_cuiaba()[:19], "%Y-%m-%d %H:%M:%S")
                   - timedelta(days=DIAS_DOENCA_NOVA)).strftime("%Y-%m-%d %H:%M:%S")

    _pais_da_doenca, _ordem_pais = _pais_de_cada_doenca(info, paises_por_doenca)

    def _fora_do_brasil(en):
        paises = paises_por_doenca.get(en)
        return bool(paises) and nome_brasil not in map(_chave_alfabetica, paises)
    doencas = [
        {
            "en": en, "pt": data["nome_pt"], "cientifico": data["nome_cientifico"],
            "culturas": doenca_culturas.get(en, set()),
            "estados": _estados_por_doenca().get(en, set()),
            "germinacao": _formatar_condicoes_germinacao(data),
            "temp_min": data["germ_temp_min"], "temp_max": data["germ_temp_max"],
            "ur_min": data["germ_ur_min"], "molhamento_horas": data["germ_molhamento_horas"],
            "agua_livre_inibe": data["germ_agua_livre_inibe"],
            "manual": models.is_manual_disease(en),
            "sem_traducao": not models.is_manual_disease(en) and (data["nome_pt"] or en) == en,
            "nova": (criadas.get(en) or "") >= limite_nova,
            "pais": _pais_da_doenca(en),
        }
        for en, data in sorted(info.items(), key=lambda kv: (_ordem_pais(_pais_da_doenca(kv[0])), _chave_alfabetica(kv[1]["nome_pt"] or kv[0])))
    ]
    culturas_ativas = models.get_culturas_ativas()
    culturas = models.get_culturas()
    # 12 nomes de pais editaveis direto no cabecalho da matriz Doencas x
    # Pais -- mesmo padrao de `culturas`/`culturas_ativas` acima. Nasce
    # com os paises de `countries.py` (ver seed em `models.init_db`),
    # mas pode virar qualquer nome dali em diante -- inclusive um pais
    # fora da America do Sul, se um dia a OneAgro vender pra outro
    # continente, sem precisar de fronteira/estacao cadastrada nele.
    paises = models.get_paises_doenca_slots()
    doenca_paises = models.get_doenca_paises()
    matriz_paises = [
        {"en": d["en"], "pt": d["pt"], "cientifico": d["cientifico"], "marcadas": doenca_paises.get(d["en"], set())}
        for d in doencas
    ]
    return render_template(
        "admin_doencas.html", doencas=doencas, culturas_ativas=culturas_ativas, ufs_br=UFS_BR, regras_acao=_regras_nivel_acao(),
        niveis_acao=NIVEIS_ACAO, concentracoes_acao=CONCENTRACOES_ACAO, culturas=culturas,
        grupos_cultura=GRUPOS_CULTURA,
        tipo_cultura=[_grupo_da_cultura(c) if c else "" for c in culturas],
        paises=paises, matriz_paises=matriz_paises, fusoes=models.get_fusoes_doencas(),
        nova_doenca=(request.args.get("nova") or "").strip()[:80],
    )


# Guia de manejo -- identificacao precoce (pedido do Alan, 15/11/2026): sintomas iniciais, objetivo e fonte de
# cada doenca (`protocolo_manejo.PROTOCOLO`, pesquisa Embrapa/Fundacao Rio Verde) gravados UMA vez na doenca do
# site de mesmo nome (ou um dos outros nomes) e, sem doenca no site, em "protocolo:<nome>" (setting
# `protocolo_manejo_semeado_v3`, que trocou os textos do 1o documento). Depois disso o que vale e' o que o Master
# edita na aba Manejo e Fungicidas -- o PDF sai so' do que esta' gravado.
def _chave_doenca(nome):
    return " ".join(re.sub(r"[-/()]", " ", _chave_alfabetica(nome)).split())


def _semear_monitoramento(translations):
    feitos = set(json.loads(models.get_setting("protocolo_manejo_semeado_v3") or "[]"))
    faltam = [p for p in protocolo_manejo.PROTOCOLO if p[1] not in feitos]
    if not faltam:
        return
    por_chave = {}
    for doenca_en, info in translations.items():
        por_chave.setdefault(_chave_doenca(info.get("nome_pt") or ""), []).append(doenca_en)
    for _cultura, nome, outros, sintomas, objetivo, fonte in faltam:
        achadas = [d for n in [nome] + outros for d in por_chave.get(_chave_doenca(n), [])]
        for chave in achadas or [f"protocolo:{nome}"]:
            models.set_fungicida_monitoramento(chave, sintomas, objetivo, fonte)
        feitos.add(nome)
    models.set_setting("protocolo_manejo_semeado_v3", json.dumps(sorted(feitos)))


def _guia_objetivo_geral():
    gravado = models.get_setting("guia_objetivo_geral")
    return gravado if gravado is not None else "\n".join(protocolo_manejo.OBJETIVO_GERAL)


def _guia_fontes():
    gravado = models.get_setting("guia_fontes")
    return gravado if gravado is not None else "\n".join(protocolo_manejo.FONTES)


def _secoes_guia_manejo(translations):
    """Itens 1, 2, 3... do guia de manejo (uma secao por cultura), os mesmos na aba Manejo e Fungicidas
    (blocos editaveis) e no PDF (pedido do Alan, 15/11/2026). Cada item: `chave` (doenca do site, ou
    "protocolo:<nome>" pra doenca do documento que nao esta' cadastrada), nome, cientifico, texto,
    objetivo, outras_culturas. Texto gravado (mesmo vazio) vale; sem nada gravado, o do documento.
    Secao = 1a cultura marcada da doenca em Doenças/Culturas; sem cultura, a do documento; doenca fora
    do documento e sem cultura = "Outras culturas"."""
    _semear_monitoramento(translations)
    gravados = models.get_all_fungicida_monitoramento()
    culturas_site = models.get_culturas_ativas()
    doenca_culturas = models.get_doenca_culturas()
    protocolo_por_chave = {}
    for item in protocolo_manejo.PROTOCOLO:
        for n in [item[1]] + item[2]:
            protocolo_por_chave.setdefault(_chave_doenca(n), item)
    grupos, usados = {}, set()

    def incluir(chave, nome, cientifico, culturas, protocolo):
        grav = gravados.get(chave)
        texto = grav["texto"] if grav else (protocolo[3] if protocolo else "")
        objetivo = grav["objetivo"] if grav else (protocolo[4] if protocolo else "")
        fonte = grav["fonte"] if grav else (protocolo[5] if protocolo else "")
        grupo = culturas[0] if culturas else (protocolo[0] if protocolo else "Outras culturas")
        grupos.setdefault(grupo, []).append({"chave": chave, "nome": nome, "cientifico": cientifico, "texto": texto,
                                             "objetivo": objetivo, "fonte": fonte, "outras_culturas": culturas[1:]})

    for d, info in translations.items():
        protocolo = protocolo_por_chave.get(_chave_doenca(info.get("nome_pt") or ""))
        if d not in gravados and not protocolo:
            continue
        # Doenca do guia que acabou de ser cadastrada em Doenças e Culturas: o que foi editado no
        # "protocolo:<nome>" (selo "não cadastrada") passa pra ela (pedido do Alan, 15/11/2026).
        if protocolo and d not in gravados and f"protocolo:{protocolo[1]}" in gravados:
            models.mover_fungicida_monitoramento(f"protocolo:{protocolo[1]}", d)
            gravados[d] = gravados.pop(f"protocolo:{protocolo[1]}")
        if protocolo:
            usados.add(protocolo[1])
        culturas = [c for c in culturas_site if c in doenca_culturas.get(d, set())]
        incluir(d, info["nome_pt"], info.get("nome_cientifico") or "", culturas, protocolo)
    for protocolo in protocolo_manejo.PROTOCOLO:
        if protocolo[1] not in usados:
            incluir(f"protocolo:{protocolo[1]}", protocolo[1], "", [], protocolo)
    ordem = culturas_site + [c for c in dict.fromkeys(p[0] for p in protocolo_manejo.PROTOCOLO) if c not in culturas_site]
    ordem += ["Outras culturas"]
    return [(g, sorted(grupos[g], key=lambda i: _chave_alfabetica(i["nome"]))) for g in ordem if g in grupos]


@app.route("/admin/fungicidas/guia-manejo.pdf")
@aba_required("fungicidas")
def guia_manejo_pdf():
    """Guia de manejo em PDF: os mesmos itens dos blocos da aba (so' os preenchidos) + as secoes fixas
    do documento."""
    secoes = [(g, [i for i in itens if i["texto"].strip() or i["objetivo"].strip()])
              for g, itens in _secoes_guia_manejo(_load_translations())]
    agora = weather_forecast._agora_cuiaba()
    linhas = lambda texto: [l.strip() for l in (texto or "").splitlines() if l.strip()]
    pdf = export_pdf.build_guia_manejo_pdf([(g, itens) for g, itens in secoes if itens],
                                           objetivo_geral=linhas(_guia_objetivo_geral()), fontes=linhas(_guia_fontes()),
                                           extraido_em=agora.strftime("Extraído em %d/%m/%Y %H:%M"))
    return send_file(io.BytesIO(pdf), mimetype="application/pdf", as_attachment=True,
                     download_name=_nome_arquivo("Guia_Manejo", "pdf", com_hora=True))


@app.route("/admin/fungicidas", methods=["GET", "POST"])
@aba_required("fungicidas")
def admin_fungicidas():
    if request.method == "POST":
        culturas_ativas = models.get_culturas_ativas()
        for row_id in request.form.getlist("row_id"):
            key = request.form.get(f"key__{row_id}")
            if not key:
                continue
            doenca, tipo, idx_str = key.split("|", 2)
            idx = int(idx_str)
            ingrediente = request.form.get(f"ingrediente__{row_id}", "").strip()
            classe = request.form.get(f"classe__{row_id}", "")
            rec = fungicida_data.get_recomendacao(doenca)
            itens_padrao = rec[tipo + "s"]["itens"] if rec else []
            default_item = itens_padrao[idx] if idx < len(itens_padrao) else None
            is_default = (
                default_item is not None
                and ingrediente == default_item["ingrediente"] and classe == (default_item["classe"] or "")
            )
            if is_default:
                # Sem edicao real -- nao grava override, assim a linha
                # continua acompanhando fungicida_data.py se ele mudar depois.
                models.delete_fungicida_override(doenca, tipo, idx)
            elif not ingrediente:
                if default_item is not None and _fungicida_proibido(tipo, default_item["ingrediente"]):
                    # Padrao proibido (aparece vazio na tela) -- nao vira "removido",
                    # a linha continua livre pros botoes do Agrofit.
                    models.delete_fungicida_override(doenca, tipo, idx)
                elif default_item is not None:
                    # Item padrao apagado de proposito -- marca como
                    # removido (fica vazio de vez, ver `removido` em
                    # `_apply_fungicida_overrides`) em vez de simplesmente
                    # descartar o override e deixar o padrao original
                    # reaparecer sozinho no proximo carregamento.
                    models.save_fungicida_override(doenca, tipo, idx, "", "", True)
                else:
                    # Linha extra de biologico nunca preenchida -- nada a
                    # gravar.
                    models.delete_fungicida_override(doenca, tipo, idx)
            else:
                models.save_fungicida_override(doenca, tipo, idx, ingrediente, classe, False)
            if tipo == "quimico":
                marcadas = set(request.form.getlist(f"cultura_ok__{row_id}"))
                bloqueadas = [c for c in culturas_ativas if c not in marcadas]
                models.set_fungicida_registro_bloqueado(doenca, tipo, idx, bloqueadas)
        for doenca, nota in zip(request.form.getlist("nota_doenca_key"), request.form.getlist("nota_doenca")):
            models.set_fungicida_nota(doenca, nota.strip())
        objetivos = request.form.getlist("monitoramento_objetivo")
        fontes = request.form.getlist("monitoramento_fonte")
        for k, (doenca, texto) in enumerate(zip(request.form.getlist("monitoramento_key"), request.form.getlist("monitoramento"))):
            objetivo = objetivos[k].strip() if k < len(objetivos) else None
            fonte = fontes[k].strip() if k < len(fontes) else None
            models.set_fungicida_monitoramento(doenca, texto.strip(), objetivo, fonte)
        for campo in ("guia_objetivo_geral", "guia_fontes"):
            if campo in request.form:
                models.set_setting(campo, request.form[campo].strip())
        translations = _load_translations()
        for doenca, cientifico in zip(request.form.getlist("cientifico_key"), request.form.getlist("cientifico")):
            info = translations.get(doenca)
            if info and cientifico.strip() != (info.get("nome_cientifico") or ""):
                models.save_disease_translation(doenca, info["nome_pt"], cientifico.strip())
        return _save_response("Recomendacoes de fungicidas atualizadas.", "admin_fungicidas")

    overrides = models.get_all_fungicida_overrides()
    registro_bloqueado = models.get_all_fungicida_registro_bloqueado()
    culturas_ativas = models.get_culturas_ativas()
    doenca_paises = models.get_doenca_paises()
    translations = _load_translations()
    notas = models.get_all_fungicida_notas()
    secoes_guia = _secoes_guia_manejo(translations)
    no_guia = {i["chave"] for _, itens in secoes_guia for i in itens}
    fora_do_guia = sorted(((d, info["nome_pt"]) for d, info in translations.items() if d not in no_guia),
                          key=lambda x: _chave_alfabetica(x[1]))
    nome_brasil = countries.get_country("BR")["nome"]
    bandeira_por_nome = {
        _chave_alfabetica(info["nome"]): "".join(chr(0x1F1E6 + ord(letra) - ord("A")) for letra in codigo)
        for codigo, info in countries.COUNTRIES.items()
    }

    doencas_data = []
    row_counter = 0
    # Mesma logica de Doenças/Culturas (pedido do Alan, 12/11/2026): grupos por
    # pais de origem, Brasil primeiro, ordem alfabetica dentro de cada pais.
    _pais_da_doenca, _ordem_pais = _pais_de_cada_doenca(translations, doenca_paises)
    doencas_ordenadas = sorted(
        translations.items(),
        key=lambda kv: (_ordem_pais(_pais_da_doenca(kv[0])), _chave_alfabetica(kv[1]["nome_pt"])),
    )
    for doenca_en, info in doencas_ordenadas:
        rotulo = info["nome_pt"]
        # Mesma info da matriz Doencas x Pais (aba Doencas) -- sem nenhum
        # pais marcado la' significa "se aplica a qualquer pais" (mesmo
        # "nunca escondida por engano" da matriz), mostrado aqui vazio em
        # vez de listar todo pais registrado.
        paises_doenca = sorted(doenca_paises.get(doenca_en, set()))
        bandeiras = [(bandeira_por_nome.get(_chave_alfabetica(nome)), nome) for nome in paises_doenca]
        rec = fungicida_data.get_recomendacao(doenca_en)
        if not rec:
            doencas_data.append({
                "doenca": doenca_en, "rotulo": rotulo, "grupos": [], "sem_dados": True, "paises": paises_doenca,
                "pais": _pais_da_doenca(doenca_en),
                "bandeiras": bandeiras,
                "nota": notas.get(doenca_en, ""),
                "cientifico": info.get("nome_cientifico") or "",
                "pesquisa_fora_brasil": bool(paises_doenca) and _chave_alfabetica(nome_brasil) not in map(_chave_alfabetica, paises_doenca),
            })
            continue
        grupos = []
        for tipo, grupo in (("quimico", rec["quimicos"]), ("biologico", rec["biologicos"])):
            n_real = len(grupo["itens"])
            # Sempre pelo menos 10 quimicos e 4 biologicos (linhas vazias
            # pra preencher a mao ou pelo botao Agrofit).
            n = fungicida_data.n_linhas(tipo, n_real)
            ordem = models.get_fungicida_ordem(doenca_en, tipo, n)
            linhas = []
            for posicao, idx in enumerate(ordem):
                item = grupo["itens"][idx] if idx < n_real else {"ingrediente": "", "classe": ""}
                override = overrides.get((doenca_en, tipo, idx))
                culturas_bloqueadas = registro_bloqueado.get((doenca_en, tipo, idx), set())
                ingrediente = override["ingrediente"] if override else item["ingrediente"]
                if _fungicida_proibido(tipo, ingrediente):
                    ingrediente = ""  # banido/sem registro ou nao-biologico: linha vazia, pronta pra preencher
                linhas.append({
                    "row_id": row_counter,
                    "key": f"{doenca_en}|{tipo}|{idx}",
                    "doenca": doenca_en,
                    "tipo": tipo,
                    "idx": idx,
                    "ingrediente": ingrediente,
                    "classe": (override["classe"] if override else item["classe"]) or "",
                    "pode_subir": posicao > 0,
                    "pode_descer": posicao < n - 1,
                    # Linha sem produto: nenhuma cultura marcada.
                    "culturas_registradas": [c for c in culturas_ativas if c not in culturas_bloqueadas] if ingrediente else [],
                })
                row_counter += 1
            grupos.append({
                "tipo": tipo, "titulo": "Quimicos" if tipo == "quimico" else "Biologicos",
                "fonte": grupo["fonte"], "fonte_url": grupo["fonte_url"], "linhas": linhas,
            })
        doencas_data.append({
            "doenca": doenca_en, "rotulo": rotulo, "grupos": grupos, "sem_dados": False, "paises": paises_doenca,
            "pais": _pais_da_doenca(doenca_en),
            "bandeiras": bandeiras,
            "nota": notas.get(doenca_en, ""),
            "cientifico": info.get("nome_cientifico") or "",
            # Agrofit/MAPA e' o registro do Brasil -- doenca marcada so' pra
            # outro pais fica de fora (ver `aplicar_pesquisa_registro`).
            "pesquisa_fora_brasil": bool(paises_doenca) and _chave_alfabetica(nome_brasil) not in map(_chave_alfabetica, paises_doenca),
        })

    return render_template(
        "admin_fungicidas.html", doencas_data=doencas_data, culturas_ativas=culturas_ativas,
        agrofit=agrofit_dados.status(), secoes_guia=secoes_guia, fora_do_guia=fora_do_guia,
        titulo_secao_guia=export_pdf._titulo_secao_cultura,
        guia_objetivo_geral=_guia_objetivo_geral(), guia_fontes=_guia_fontes(),
    )


@app.route("/admin/fungicidas/agrofit-status")
@aba_required("fungicidas")
def agrofit_status():
    return jsonify(agrofit_dados.status())


@app.route("/admin/fungicidas/agrofit-enviar", methods=["POST"])
@aba_required("fungicidas")
def agrofit_enviar_arquivo():
    arquivo = request.files.get("arquivo")
    if not arquivo or not arquivo.filename:
        flash("Escolha o arquivo do Agrofit (.csv ou .zip).", "warning")
        return redirect(url_for("admin_fungicidas"))
    if agrofit_dados.status()["baixando"]:
        flash("Já tem uma atualização da base em andamento -- aguarde terminar.", "warning")
        return redirect(url_for("admin_fungicidas"))
    destino = agrofit_dados.INDICE_PATH.with_suffix(".upload")
    arquivo.save(destino)
    agrofit_dados.importar_em_segundo_plano(destino)
    return redirect(url_for("admin_fungicidas"))


@app.route("/admin/fungicidas/agrofit-atualizar", methods=["POST"])
@aba_required("fungicidas")
def agrofit_atualizar_agora():
    agrofit_dados.atualizar_em_segundo_plano(forcar=True)
    if request.headers.get("X-Progresso") == "1":
        return jsonify(ok=True)
    return redirect(url_for("admin_fungicidas"))


def _ingredientes_da_biblioteca(doenca, tipo):
    """[(idx, ingrediente)] de todas as linhas (10 quimicos / 4 biologicos)
    da doenca na Biblioteca, ja com as edicoes do admin; ingrediente ""
    = linha vazia, None = removida de proposito."""
    rec = fungicida_data.get_recomendacao(doenca)
    padrao = rec[tipo + "s"]["itens"] if rec else []
    overrides = models.get_all_fungicida_overrides()
    linhas = []
    for idx in range(fungicida_data.n_linhas(tipo, len(padrao))):
        override = overrides.get((doenca, tipo, idx))
        if override and override["removido"]:
            linhas.append((idx, None))
        else:
            ingrediente = override["ingrediente"] if override else (padrao[idx]["ingrediente"] if idx < len(padrao) else "")
            linhas.append((idx, "" if _fungicida_proibido(tipo, ingrediente) else ingrediente))
    return linhas


def _culturas_equivalentes(achados):
    return {c: agrofit_dados.cultura_do_agrofit(c, achados["culturas"]) for c in models.get_culturas_ativas()}


def _gravar_culturas_registradas(doenca, idx, marcadas, equivalentes, bloqueios):
    """Desmarca as culturas sem registro de um quimico; cultura que o
    Agrofit nao tem fica como esta."""
    bloqueadas = {
        c for c, nomes in equivalentes.items()
        if (c not in marcadas if nomes else c in bloqueios.get((doenca, "quimico", idx), set()))
    }
    models.set_fungicida_registro_bloqueado(doenca, "quimico", idx, sorted(bloqueadas))


def _marcar_registros_novos(doenca, idxs, achados):
    """Quimicos que o botao acabou de trazer: ja' saem com as culturas
    registradas marcadas."""
    equivalentes = _culturas_equivalentes(achados)
    bloqueios = models.get_all_fungicida_registro_bloqueado()
    linhas = dict(_ingredientes_da_biblioteca(doenca, "quimico"))
    for idx in idxs:
        chave = agrofit_dados.chave_quimico(linhas.get(idx) or "")
        registradas = agrofit_dados.culturas_cobertas(chave, achados["quimico"]) if chave else set()
        marcadas = {c for c, nomes in equivalentes.items() if nomes & registradas}
        _gravar_culturas_registradas(doenca, idx, marcadas, equivalentes, bloqueios)


def _agrofit_completar_lista(doenca, tipo, achados):
    """Operacao "Quimicos"/"Biologicos" do botao Agrofit: completa as
    linhas vazias da doenca (inclusive as apagadas na mao ou limpas pelo
    botao Registros) com os produtos mais registrados pro fungo (os que
    ja estao na lista ficam). Doenca sem nada no fungicida_data.py
    (manual ou do BioScout ainda nao pesquisada) e ainda sem nenhum
    produto daquele tipo tem a lista inteira vinda do Agrofit."""
    chave = agrofit_dados.chave_biologico if tipo == "biologico" else agrofit_dados.chave_quimico
    candidatos = sorted(
        (c for c in achados[tipo] if not _fungicida_proibido(tipo, achados["nomes"][c])),
        key=lambda c: (-len(achados[tipo][c]), c),
    )
    rec = fungicida_data.get_recomendacao(doenca)
    if fungicida_data.RECOMENDACOES.get(doenca) is None and not (rec and rec[tipo + "s"]["itens"]):
        itens = [achados["nomes"][c] for c in candidatos[: fungicida_data.LINHAS_POR_TIPO[tipo]]]
        models.set_fungicidas_importados(doenca, tipo, itens)
        fungicida_data.limpar_cache_importados()
        if tipo == "quimico":
            _marcar_registros_novos(doenca, range(len(itens)), achados)
        return f"{len(itens)} {'biologico(s)' if tipo == 'biologico' else 'quimico(s)'} trazido(s) do Agrofit."
    linhas = _ingredientes_da_biblioteca(doenca, tipo)
    existentes = {chave(ing) for _, ing in linhas if ing}
    vazias = [idx for idx, ing in linhas if not ing]
    novos = [c for c in candidatos if c not in existentes]
    for idx, c in zip(vazias, novos):
        models.save_fungicida_override(doenca, tipo, idx, achados["nomes"][c], "", False)
    if tipo == "quimico":
        _marcar_registros_novos(doenca, vazias[:len(novos)], achados)
    n = min(len(vazias), len(novos))
    if not vazias:
        return "Lista ja completa -- nenhuma linha vazia para preencher."
    return f"{n} produto(s) novo(s) nas {len(vazias)} linha(s) vazia(s)."


# Tempo maximo do botao Registros lendo bulas da ADAPAR (o gunicorn
# corta a requisicao em 60s).
_ADAPAR_PRAZO_S = 40


def _agrofit_registros(doenca, achados):
    """Operacao "Registros": em cada quimico da doenca, marca as culturas
    com registro pro fungo (produto registrado, ou mistura de tanque de
    produtos registrados -- `agrofit_dados.culturas_cobertas`) e desmarca
    as sem registro. Cultura que o Agrofit nao marcou passa por uma
    segunda conferencia nas bulas da ADAPAR (`adapar`) -- ex.: soja pra
    Alternaria (pedido do Alan, 18/10/2026). Produto sem nenhuma cultura
    no Agrofit nem na ADAPAR: a linha fica vazia pra uma nova busca no
    botao Quimicos. ADAPAR fora do ar: fica so' o que o Agrofit marcou
    (produto sem nenhuma cultura fica, desmarcado). Linha vazia: tudo
    desmarcado. Cultura que o Agrofit nao tem fica como esta."""
    bloqueios = models.get_all_fungicida_registro_bloqueado()
    equivalentes = _culturas_equivalentes(achados)
    todas = sorted(equivalentes)
    conferiveis = {c for c, nomes in equivalentes.items() if nomes}
    linhas, a_conferir = [], []
    for idx, ingrediente in _ingredientes_da_biblioteca(doenca, "quimico"):
        chave = agrofit_dados.chave_quimico(ingrediente) if ingrediente else ""
        registradas = agrofit_dados.culturas_cobertas(chave, achados["quimico"]) if chave else set()
        marcadas = {c for c, nomes in equivalentes.items() if nomes & registradas}
        linhas.append((idx, ingrediente, chave, marcadas))
        if chave and conferiveis - marcadas:
            a_conferir.append(chave)

    adapar_culturas, adapar_erro = {}, None
    if a_conferir:
        marcas = agrofit_dados.marcas_por_chave()
        partes = {p for chave in a_conferir for p in chave.split(" + ")}
        # Bulas do proprio produto primeiro; depois as de cada ingrediente
        # (mistura de tanque).
        alvo_marcas = dict(sorted(
            ((k, m) for k, m in marcas.items() if set(k.split(" + ")) <= partes),
            key=lambda km: (km[0] not in a_conferir, -len(km[0].split(" + ")), km[0]),
        ))
        # Todas as culturas do Agrofit entram como referencia na bula: na
        # tabela "Soja ... Tomate - Alternaria", a Alternaria e' do tomate.
        do_site = set().union(*equivalentes.values())
        nomes_culturas = {f"outra:{c}": {agrofit_dados.normalizar(c)} for c in achados["culturas"] if c not in do_site}
        nomes_culturas.update({
            c: {agrofit_dados.normalizar(c)} | {agrofit_dados.normalizar(n) for n in nomes}
            for c, nomes in equivalentes.items() if nomes
        })
        if not marcas:
            adapar_erro = "base do Agrofit sem as marcas comerciais -- atualize a base"
        else:
            try:
                adapar_culturas = adapar.culturas_registradas(
                    alvo_marcas, achados["pragas"], nomes_culturas, time.monotonic() + _ADAPAR_PRAZO_S,
                )
            except adapar.Indisponivel as exc:
                adapar_erro = str(exc)

    com_registro, pela_adapar, limpos, sem_conferir = 0, [], [], []
    for idx, ingrediente, chave, marcadas in linhas:
        if chave and adapar_erro is None:
            novas = (agrofit_dados.culturas_cobertas(chave, adapar_culturas) & conferiveis) - marcadas
            if novas:
                pela_adapar.append(f"{ingrediente} ({', '.join(sorted(novas))})")
                marcadas = marcadas | novas
            elif not marcadas:
                models.save_fungicida_override(doenca, "quimico", idx, "", "", True)
                limpos.append(ingrediente)
        elif chave and not marcadas:
            sem_conferir.append(ingrediente)
        if chave and marcadas:
            com_registro += 1
        if not chave or not marcadas:
            models.set_fungicida_registro_bloqueado(doenca, "quimico", idx, todas)
        else:
            _gravar_culturas_registradas(doenca, idx, marcadas, equivalentes, bloqueios)
    msg = f"{com_registro} quimico(s) com registro (culturas marcadas)."
    if pela_adapar:
        msg += " Culturas confirmadas na bula da ADAPAR: " + "; ".join(pela_adapar) + "."
    elif a_conferir and adapar_erro is None:
        msg += " Nenhuma cultura a mais nas bulas da ADAPAR."
    if limpos:
        msg += (" Sem registro no Agrofit nem na ADAPAR (linha limpa -- use o botao Quimicos): "
                + "; ".join(limpos) + ".")
    if adapar_erro:
        msg += f" Nao deu pra conferir na ADAPAR ({adapar_erro})."
        if sem_conferir:
            msg += " Culturas desmarcadas: " + "; ".join(sem_conferir) + "."
    return msg


_OPERACOES_AGROFIT = ("quimicos", "biologicos", "registros")


@app.route("/admin/fungicidas/aplicar-pesquisa-registro", methods=["POST"])
@aba_required("fungicidas")
def aplicar_pesquisa_registro():
    """Botoes "Agrofit" de UMA doenca da Biblioteca de fungicidas, cada um
    com uma operacao separada (`operacao`): "quimicos" e "biologicos"
    completam a lista daquele tipo, "registros" marca/desmarca as culturas
    dos quimicos. Busca na base aberta do Agrofit/MAPA (`agrofit_dados`)
    pelo nome cientifico do fungo -- mesmo padrao pra doenca do BioScout ou
    manual. Agrofit/MAPA e' o registro do BRASIL -- doenca marcada na
    matriz Doencas x Pais SO' pra outro pais fica de fora (sem nenhum pais
    marcado = vale pra qualquer pais, entra)."""
    doenca = request.form.get("doenca", "")
    operacao = request.form.get("operacao", "")
    nome_cientifico = (request.form.get("nome_cientifico") or "").strip()
    info = _load_translations().get(doenca)
    if not info or operacao not in _OPERACOES_AGROFIT:
        return jsonify({"ok": False, "erro": "Pedido invalido."}), 400
    if nome_cientifico != (info.get("nome_cientifico") or ""):
        models.save_disease_translation(doenca, info["nome_pt"], nome_cientifico)
    paises_da_doenca = models.get_doenca_paises().get(doenca)
    if paises_da_doenca and _chave_alfabetica(countries.get_country("BR")["nome"]) not in map(_chave_alfabetica, paises_da_doenca):
        return jsonify({"ok": False, "erro": "Doenca marcada so' pra outro pais -- Agrofit/MAPA e' o registro do Brasil."}), 400
    if not agrofit_dados.status()["baixado_em"]:
        agrofit_dados.atualizar_em_segundo_plano()
        return jsonify({
            "ok": False,
            "erro": "A base do Agrofit/MAPA ainda esta sendo baixada -- tente de novo em alguns minutos.",
        }), 409
    achados = agrofit_dados.registros(nome_cientifico)
    if not achados["pragas"]:
        return jsonify({
            "ok": False,
            "erro": f"Nenhum produto registrado no Agrofit para '{nome_cientifico or 'vazio'}'. "
                    "Confira o nome cientifico (genero e especie do fungo).",
        }), 404
    if operacao == "registros":
        if fungicida_data.get_recomendacao(doenca) is None:
            return jsonify({"ok": False, "erro": "Essa doenca ainda nao tem quimicos -- use antes o botao Quimicos."}), 400
        resumo = _agrofit_registros(doenca, achados)
    else:
        resumo = _agrofit_completar_lista(doenca, operacao[:-1], achados)
    pragas = ", ".join(p.capitalize() for p in achados["pragas"][:6]) + ("..." if len(achados["pragas"]) > 6 else "")
    return jsonify({"ok": True, "mensagem": f"Agrofit ({pragas}): {resumo}"})


# Condicoes de germinacao de esporos por NOME CIENTIFICO do fungo
# (pedido do usuario, 16/10/2026 -- antes era por nome em ingles do
# BioScout). Chave = "genero especie" ou so' "genero" (minusculo, sem
# acento); `_pesquisa_germinacao_por_cientifico` tenta especie e depois
# genero. Valores de literatura de fitopatologia (EMBRAPA, APS, Crop
# Protection Network, UC IPM, PNW Pest Management Handbooks, Cornell/
# extensao) -- os mesmos ja usados antes por nome em ingles, mais alguns
# fungos comuns em soja/milho/algodao pra' doenca cadastrada a mao.
# Sempre editaveis no quadro da doenca.
_G = lambda tmin, tmax, ur, molh, inibe=False: {  # noqa: E731
    "temp_min": tmin, "temp_max": tmax, "ur_min": ur, "molhamento_horas": molh, "agua_livre_inibe": inibe,
}
_PESQUISA_GERMINACAO = {
    "colletotrichum": _G(20, 28, 95, 6),           # antracnose
    "septoria": _G(15, 30, 80, 6),                 # septoriose
    "phakopsora": _G(15, 28, 95, 6),               # ferrugem asiatica da soja
    "phakopsora pachyrhizi": _G(15, 28, 95, 6),
    "puccinia": _G(16, 23, 90, 6),                 # ferrugens (P. sorghi -- ferrugem comum do milho)
    "puccinia sorghi": _G(16, 23, 90, 6),
    "puccinia polysora": _G(22, 30, 95, 6),        # ferrugem polissora do milho (mais quente)
    "fusarium": _G(25, 30, 85, 8),
    "corynespora": _G(25, 30, 90, 12),             # mancha-alvo
    "corynespora cassiicola": _G(25, 30, 90, 12),
    "alternaria": _G(20, 30, 90, 8),               # A. solani: molhamento minimo 4h, severidade crescente ate' 12h
    "moniliophthora": _G(25, 30, 90, 18),
    # Oidio: agua livre ATRAPALHA a germinacao dos conidios.
    "erysiphe": _G(20, 25, 80, None, True),
    "podosphaera": _G(20, 25, 80, None, True),
    "erysiphe necator": _G(20, 25, 80, None, True),
    "microsphaera": _G(20, 25, 80, None, True),
    "botrytis": _G(15, 28, 90, 15),                # mofo cinzento: 15h de molhamento a >=15 C
    "botrytis cinerea": _G(15, 28, 90, 15),
    # Botryosphaeriaceae (cancro/podridao de cacho, entra por ferimento de poda).
    "botryosphaeria": _G(20, 30, 90, 24),
    "neofusicoccum": _G(20, 30, 90, 24),
    "diplodia": _G(20, 30, 90, 24),
    "lasiodiplodia": _G(20, 30, 90, 24),
    "eutypa": _G(10, 30, 90, 12),
    "eutypa lata": _G(10, 30, 90, 12),
    "plasmopara viticola": _G(10, 25, 90, 24),    # mildio da videira, regra 10-10-24
    "plasmopara": _G(10, 25, 90, 24),
    "helminthosporium solani": _G(15, 25, 90, 24),  # sarna prateada (armazenamento)
    "phytophthora infestans": _G(10, 25, 90, 11),  # requeima, criterio "Smith Period"
    "cercospora": _G(22, 30, 90, 12),              # crestamento/olho-de-ra (soja), cercosporiose (milho)
    "cercospora zeae": _G(22, 30, 95, 12),
    "sclerotinia": _G(15, 25, 90, 16),             # mofo-branco: molhamento prolongado
    "sclerotinia sclerotiorum": _G(15, 25, 90, 16),
    "exserohilum": _G(18, 27, 90, 6),              # helmintosporiose do milho
    "exserohilum turcicum": _G(18, 27, 90, 6),
    "bipolaris": _G(20, 32, 90, 6),
    "bipolaris maydis": _G(20, 32, 90, 6),
    "ramularia": _G(18, 30, 90, 12),               # mancha de ramularia (algodao)
    "ramularia areola": _G(18, 30, 90, 12),
    "ramulariopsis": _G(18, 30, 90, 12),           # ramularia do algodao (nome atual)
    "myrothecium": _G(20, 32, 90, 12),             # mancha de mirotecio (algodao, soja)
    "myrothecium roridum": _G(20, 32, 90, 12),
    "diaporthe": _G(20, 30, 90, 12),               # cancro da haste / seca da vagem (soja)
    "phomopsis": _G(20, 30, 90, 12),
    "pseudocercospora griseola": _G(16, 28, 90, 7),  # mancha angular do feijao
    "uromyces": _G(17, 27, 95, 8),                 # ferrugem do feijao
    "uromyces appendiculatus": _G(17, 27, 95, 8),
    "stenocarpella": _G(25, 30, 90, 12),           # podridao/diplodia do milho
    "phaeosphaeria": _G(14, 25, 90, 12),           # mancha branca do milho
    "physopella": _G(22, 30, 95, 6),               # ferrugem tropical do milho
    "physopella zeae": _G(22, 30, 95, 6),
    "kabatiella": _G(10, 25, 90, 12),              # olho-de-ra do milho
    "peronospora": _G(15, 25, 95, 6),              # mildio da soja
    "peronospora manshurica": _G(15, 25, 95, 6),
    "pyricularia": _G(20, 30, 90, 10),             # brusone
    "magnaporthe": _G(20, 30, 90, 10),
    "phyllosticta citricarpa": _G(15, 30, 90, 15),  # pinta preta dos citros
    "guignardia": _G(15, 30, 90, 15),
    "elsinoe": _G(15, 25, 90, 6),                  # verrugose
    "hemileia": _G(15, 28, 95, 6),                 # ferrugem do cafe
    "hemileia vastatrix": _G(15, 28, 95, 6),
    # Rizoctoniose / mela (feijao), mela da soja, queima-das-bainhas (arroz).
    "rhizoctonia": _G(25, 32, 90, 12),
    "rhizoctonia solani": _G(25, 32, 90, 12),
    "thanatephorus": _G(25, 32, 90, 12),
    "thanatephorus cucumeris": _G(25, 32, 90, 12),
    "waitea": _G(25, 32, 90, 12),                 # Rhizoctonia zeae/oryzae (mancha salmao)
    "waitea zeae": _G(25, 32, 90, 12),
    "waitea circinata": _G(25, 32, 90, 12),
    "sclerotium rolfsii": _G(25, 35, 90, 12),     # murcha de esclerocio
    "athelia rolfsii": _G(25, 35, 90, 12),
    "ascochyta": _G(15, 25, 90, 12),
    "phoma": _G(15, 25, 90, 12),
    "pyrenophora": _G(15, 28, 90, 12),             # mancha amarela / mancha reticular
    "blumeria": _G(15, 22, 80, None, True),        # oidio dos cereais
    "fusarium graminearum": _G(20, 30, 90, 48),    # giberela: 48 h de molhamento na floracao
    "gibberella": _G(20, 30, 90, 48),
    "venturia": _G(10, 24, 90, 9),                 # sarna (macieira)
    "monilinia": _G(15, 27, 90, 5),                # podridao parda
    "mycosphaerella": _G(20, 30, 90, 12),          # sigatoka
    "pseudocercospora": _G(20, 30, 90, 12),
}
_PALAVRAS_IGNORADAS_CIENTIFICO = {"spp", "sp", "and", "e", "var", "f", "complex", "complexo"}
# Nome comum (pt ou en, minusculo e sem acento) -> chave da pesquisa, pra doenca cujo nome cientifico nao diz o fungo
# (ex.: "Two Celled Spore", que o BioScout manda pra septoria). Pedido do Alan, 10/12/2026.
_APELIDOS_GERMINACAO = {
    "septoriose": "septoria", "mancha parda": "septoria", "brown spot": "septoria", "two celled spore": "septoria",
    "oidio": "erysiphe", "powdery mildew": "erysiphe", "mancha alvo": "corynespora", "target spot": "corynespora",
    "ferrugem asiatica": "phakopsora", "soybean rust": "phakopsora", "ferrugem polissora": "puccinia polysora",
    "ferrugem comum": "puccinia sorghi", "ferrugem": "puccinia", "rust": "puccinia",
    "antracnose": "colletotrichum", "anthracnose": "colletotrichum", "mofo branco": "sclerotinia",
    "white mould": "sclerotinia", "white mold": "sclerotinia", "mofo cinzento": "botrytis", "grey mould": "botrytis",
    "gray mold": "botrytis", "mancha purpura": "cercospora", "purple seed stain": "cercospora",
    "crestamento": "cercospora", "cercosporiose": "cercospora", "ramulariose": "ramularia",
    "mancha de ramularia": "ramularia", "brusone": "pyricularia", "giberela": "gibberella", "requeima": "phytophthora infestans",
    "late blight": "phytophthora infestans", "mildio": "peronospora", "downy mildew": "peronospora",
    "helmintosporiose": "exserohilum", "mancha branca": "phaeosphaeria", "podridao seca": "fusarium",
    "dry rot": "fusarium", "sigatoka": "mycosphaerella", "mela": "rhizoctonia", "vassoura de bruxa": "moniliophthora",
    "moniliase": "moniliophthora", "mancha de alternaria": "alternaria", "pinta preta": "alternaria",
    "mancha alvo do algodao": "corynespora",
}


def _culturas_sugeridas_agrofit(nome_cientifico):
    """Culturas do site em que o Agrofit tem fungicida registrado pro
    fungo -- sugestao de onde a doenca ataca."""
    try:
        do_fungo = agrofit_dados.culturas_do_fungo(nome_cientifico)
    except Exception:
        return []
    return [c for c in models.get_culturas_ativas() if agrofit_dados.cultura_do_agrofit(c, do_fungo)]


def _pesquisa_germinacao_por_cientifico(nome_cientifico):
    """(chave usada, dados) da pesquisa -- "genero especie" se houver,
    senao so' o genero; (None, None) se o nome nao tem nenhum dos dois na
    tabela (ex.: "Two Celled Spore", que o BioScout manda pra septoria)."""
    texto = unicodedata.normalize("NFKD", nome_cientifico or "").encode("ascii", "ignore").decode().lower()
    palavras = [p for p in re.findall(r"[a-z]+", texto) if p not in _PALAVRAS_IGNORADAS_CIENTIFICO]
    for i in range(len(palavras) - 1):
        chave = f"{palavras[i]} {palavras[i + 1]}"
        if chave in _PESQUISA_GERMINACAO:
            return chave, _PESQUISA_GERMINACAO[chave]
    for palavra in palavras:
        if palavra in _PESQUISA_GERMINACAO:
            return palavra, _PESQUISA_GERMINACAO[palavra]
    return None, None


def _buscar_germinacao(info):
    """(de onde veio, dados) da pesquisa de germinacao tentando, nesta ordem, o nome cientifico, o nome em ingles,
    o nome em portugues e os apelidos comuns dos tres (pedido do Alan, 10/12/2026); (None, None) se nada acha."""
    nomes = [("nome científico", info.get("nome_cientifico")), ("nome em inglês", info.get("display_name_en")),
             ("nome", info.get("nome_pt"))]
    for rotulo, nome in nomes:
        chave, dados = _pesquisa_germinacao_por_cientifico(nome)
        if dados:
            return f"{rotulo} \"{nome}\" → {chave}", dados
    for rotulo, nome in nomes:
        texto = " ".join(re.findall(r"[a-z]+", unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore")
                                    .decode().lower()))
        for apelido in sorted(_APELIDOS_GERMINACAO, key=len, reverse=True):
            if re.search(rf"\b{apelido}\b", texto):
                chave = _APELIDOS_GERMINACAO[apelido]
                return f"{rotulo} \"{nome}\" → {chave}", _PESQUISA_GERMINACAO[chave]
    return None, None


@app.route("/admin/doencas/nivel-acao", methods=["POST"])
@aba_required("doencas")
def admin_nivel_acao_salvar():
    """Regras do nivel de acao (Preparar aplicação / Acompanhar / Monitorar), salvas sozinhas."""
    f = request.form
    try:
        dias = min(5, max(1, int(f.get("dias", DIAS_RISCO_ALTO_PARA_ACAO))))
    except ValueError:
        dias = DIAS_RISCO_ALTO_PARA_ACAO
    matriz = {c: [f.get(f"acao_{c}_{i}") if f.get(f"acao_{c}_{i}") in NIVEIS_ACAO else _MATRIZ_ACAO_PADRAO[c][i]
                  for i in (0, 1)] for c in _MATRIZ_ACAO_PADRAO}
    niveis = {k: {"rotulo": " ".join(f.get(f"rotulo_{k}", "").split())[:40] or v["rotulo"],
                  "texto": " ".join(f.get(f"texto_{k}", "").split())[:300] or v["texto"]} for k, v in NIVEIS_ACAO.items()}
    models.set_setting("regras_nivel_acao", json.dumps({"dias": dias, "matriz": matriz, "niveis": niveis}, ensure_ascii=False))
    return _save_response("Regras do nível de ação salvas.", "admin_doencas")


@app.route("/admin/doencas/buscar-germinacao", methods=["POST"])
@aba_required("doencas")
def buscar_germinacao_doenca():
    """Botao "Buscar pelo nome cientifico" de UM quadro da aba Doencas --
    so' grava a germinacao daquela doenca (pedido do usuario: uma busca
    nao pode mexer no dado de outra). Usa o nome cientifico digitado no
    quadro (salva ele junto, caso o salvamento automatico ainda nao tenha
    rodado)."""
    display_name_en = request.form.get("display_name_en") or ""
    nome_cientifico = (request.form.get("nome_cientifico") or "").strip()
    info = models.get_all_disease_info().get(display_name_en)
    if info is None:
        abort(404)
    if nome_cientifico != (info.get("nome_cientifico") or ""):
        models.save_disease_translation(display_name_en, info["nome_pt"], nome_cientifico)
    # Doenca ainda sem cultura marcada: marca onde o Agrofit tem fungicida
    # registrado pro fungo.
    culturas = []
    if not models.get_doenca_culturas().get(display_name_en):
        culturas = _culturas_sugeridas_agrofit(nome_cientifico)
        if culturas:
            models.set_doenca_culturas(display_name_en, culturas)
    aviso_culturas = f" Culturas marcadas pelo Agrofit: {', '.join(culturas)}." if culturas else ""
    chave, dados = _pesquisa_germinacao_por_cientifico(nome_cientifico)
    if not dados:
        return jsonify({
            "ok": False, "culturas": culturas,
            "mensagem": f"Sem dados de germinacao para '{nome_cientifico or '(vazio)'}' -- preencha os campos a mao "
                        "(confira genero e especie do fungo)." + aviso_culturas,
        })
    models.save_disease_germ_limits(
        display_name_en, dados["temp_min"], dados["temp_max"], dados["ur_min"],
        dados["molhamento_horas"], dados["agua_livre_inibe"],
    )
    salvo = models.get_all_disease_info()[display_name_en]
    return jsonify({
        "ok": True,
        "mensagem": f"Condicoes de germinacao preenchidas pela pesquisa de '{chave}'." + aviso_culturas,
        "culturas": culturas,
        "temp_min": dados["temp_min"], "temp_max": dados["temp_max"], "ur_min": dados["ur_min"],
        "molhamento_horas": dados["molhamento_horas"], "germinacao": _formatar_condicoes_germinacao(salvo),
    })


def _sincronizar_apelidos():
    """Leituras das doencas fundidas valem pra' que ficou (`data_reader.definir_apelidos`)."""
    try:
        data_reader.definir_grafias_preferidas(models.get_all_disease_translations().keys())
        data_reader.definir_apelidos(models.apelidos_de_doencas())
    except Exception:
        app.logger.exception("Falha ao carregar as doencas fundidas")


_apelidos_lidos_em = [0.0]


@app.before_request
def _apelidos_em_dia():
    # Relido a cada 30 s (mais de um processo/replica tambem fica certo).
    if time.time() - _apelidos_lidos_em[0] > 30:
        _apelidos_lidos_em[0] = time.time()
        _sincronizar_apelidos()


@app.route("/admin/doencas/fundir", methods=["POST"])
@master_required
def fundir_doenca():
    """Botao "🔗 Fundir com..." em Doenças/Culturas (pedido do Alan, 11/11/2026)."""
    origem, destino = request.form.get("origem", ""), request.form.get("destino", "")
    info = models.get_all_disease_info()
    if origem not in info or destino not in info or origem == destino:
        flash("Escolha a doença que fica.", "error")
        return redirect(url_for("admin_doencas"))
    if models.is_manual_disease(destino) and not models.is_manual_disease(origem):
        flash(f"'{info[destino]['nome_pt']}' foi cadastrada à mão e não recebe leituras do BioScout -- junte ela "
              f"dentro de '{info[origem]['nome_pt']}' (a do BioScout fica) e depois troque o nome, se quiser.", "error")
        return redirect(url_for("admin_doencas"))
    models.fundir_doencas(origem, destino)
    _sincronizar_apelidos()
    flash(f"'{info[origem]['nome_pt']}' foi juntada em '{info[destino]['nome_pt']}'.", "success")
    return redirect(url_for("admin_doencas"))


@app.route("/admin/doencas/desfazer-fusao", methods=["POST"])
@master_required
def desfazer_fusao_doenca():
    if models.desfazer_fusao(request.form.get("origem", "")):
        _sincronizar_apelidos()
        flash("Fusão desfeita -- as duas doenças estão separadas de novo.", "success")
    return redirect(url_for("admin_doencas"))


@app.route("/admin/doencas/manual", methods=["POST"])
@aba_required("doencas")
def adicionar_doenca_manual():
    """Doenca que o BioScout nao identifica, cadastrada a mao so' pra'
    entrar no risco de infeccao pelo clima dos relatorios (pedido do
    usuario, 16/10/2026)."""
    nome = (request.form.get("nome_pt") or "").strip()
    nome_cientifico = (request.form.get("nome_cientifico") or "").strip()
    if not nome:
        return _save_response("Informe o nome da doenca.", "admin_doencas")
    chave = models.add_manual_disease(nome)
    if not nome_cientifico:
        return _save_response(
            f"Doenca '{nome}' adicionada -- preencha abaixo o nome cientifico, a germinacao e as culturas dela.",
            "admin_doencas", abrir=chave,
        )
    models.save_disease_translation(chave, nome, nome_cientifico)
    partes = []
    _, germ = _pesquisa_germinacao_por_cientifico(nome_cientifico)
    if germ:
        models.save_disease_germ_limits(
            chave, germ["temp_min"], germ["temp_max"], germ["ur_min"], germ["molhamento_horas"], germ["agua_livre_inibe"],
        )
        partes.append("germinacao preenchida pela pesquisa")
    culturas = _culturas_sugeridas_agrofit(nome_cientifico)
    if culturas:
        models.set_doenca_culturas(chave, culturas)
        partes.append("culturas marcadas pelo Agrofit (" + ", ".join(culturas) + ")")
    resumo = "; ".join(partes) if partes else "sem dados de pesquisa nem registro no Agrofit pra esse fungo -- preencha a mao"
    return _save_response(f"Doenca '{nome}' adicionada: {resumo}. Confira abaixo.", "admin_doencas", abrir=chave)


@app.route("/admin/doencas/excluir", methods=["POST"])
@aba_required("doencas")
def excluir_doenca():
    """Exclusao manual de uma doenca duplicada (mesmo fungo, nome de
    exibicao diferente -- o merge automatico so' junta grafias
    identicas, ver `models.merge_duplicate_disease_translations`),
    pedido explicito do usuario. Se o BioScout continuar reportando essa
    display_name_en, ela reaparece em branco no proximo sync."""
    display_name_en = request.form.get("display_name_en")
    if not display_name_en:
        abort(400)
    models.delete_disease_translation(display_name_en)
    return _save_response(f"Doenca '{display_name_en}' excluida.", "admin_doencas")


@app.route("/admin/fungicidas/mover", methods=["POST"])
@aba_required("fungicidas")
def mover_fungicida_item():
    doenca = request.form.get("doenca")
    tipo = request.form.get("tipo")
    direction = request.form.get("direction")
    idx = request.form.get("idx")
    rec = fungicida_data.get_recomendacao(doenca) if doenca else None
    if rec and tipo in models.TIPOS_PRODUTO and direction in ("up", "down") and idx is not None:
        n_real = len(rec[tipo + "s"]["itens"])
        n = fungicida_data.n_linhas(tipo, n_real)
        models.move_fungicida_item(doenca, tipo, int(idx), direction, n)
    return redirect(url_for("admin_fungicidas"))


@app.route("/admin/users")
@aba_required("usuarios")
def admin_users():
    users = models.get_all_users(com_clientes=True)
    site_name_by_id = {s["id"]: s["site_name"] for s in models.get_all_sites()}
    # So' conta fazenda que existe e esta' ativa (apagada/oculta nao entra no numero).
    report_counts = {u["id"]: len(models.get_user_report_site_ids(u["id"]) & site_name_by_id.keys()) for u in users}
    permission_counts = {u["id"]: len(models.get_user_permitted_site_ids(u["id"]) & site_name_by_id.keys()) for u in users}
    subordinados_by_owner = {}
    grupos = {}
    for u in users:
        subs = models.get_owner_subordinados(u["id"])
        for sub in subs:
            sub["fazendas"] = "; ".join(sorted(
                _nome_sem_grupo(site_name_by_id[sid]) for sid in sub["site_ids"] if sid in site_name_by_id
            ))
        subordinados_by_owner[u["id"]] = subs
        # Coluna Grupo (pedido do Alan, 10/11/2026): cliente = grupo do cadastro;
        # equipe/usuario = grupos das fazendas que ele recebe.
        if u["is_cliente"]:
            nomes = [((models.get_cadastro_do_usuario(u["id"]) or {}).get("grupo_economico") or "").strip()]
        else:
            nomes = [_grupo_economico_da_fazenda(site_name_by_id[sid])
                     for sid in models.get_user_report_site_ids(u["id"]) if sid in site_name_by_id]
        vistos = {}
        for n in nomes:
            if n:
                vistos.setdefault(n.lower(), n)
        grupos[u["id"]] = ", ".join(sorted(vistos.values(), key=str.lower))
    subordinado_counts = {uid: len(subs) for uid, subs in subordinados_by_owner.items() if subs}
    # Cartao de cada pessoa (cliente do app ou cadastro do site) com assinatura/plano/cortesia/grupo/data
    # limite -- veio de Gerenciar Clientes (pedido do Alan, 23/11/2026). So' Master; abrir marca os novos como vistos.
    extra = {}
    if current_user.is_master:
        pessoas, sem_cadastro = _pessoas_para_gerenciar()
        models.marcar_cadastros_vistos()
        extra = dict(pessoa_por_user={p["user_id"]: p for p in pessoas if p.get("user_id")}, sem_cadastro=sem_cadastro,
                     perfis=PERFIS_CADASTRO, planos=models.get_planos(),
                     dados_desde_por_user=models.dados_desde_por_usuario())
    return render_template(
        "admin_users.html", users=users, default_password=models.DEFAULT_PASSWORD,
        niveis=NIVEIS_ACESSO, nivel_acesso=_nivel_acesso,
        report_counts=report_counts, permission_counts=permission_counts,
        subordinado_counts=subordinado_counts, subordinados_by_owner=subordinados_by_owner, grupos=grupos,
        fazendas_para_novo=sorted(({"id": i, "nome": _nome_exibicao(n)} for i, n in site_name_by_id.items()),
                                  key=lambda f: _chave_alfabetica(f["nome"])),
        **extra,
    )


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_valid_email(email):
    return bool(_EMAIL_RE.match(email))


def _is_valid_phone(phone):
    """So digitos, com codigo do pais (ex.: 5511999999999) -- formato
    exigido pelo WhatsApp/Baileys pra montar o JID do destinatario. Aceita
    10 a 15 digitos pra nao travar numeros de outros paises."""
    return phone.isdigit() and 10 <= len(phone) <= 15


def _telefone_from_form(form):
    """Monta o telefone (so digitos) a partir das duas caixas do
    formulario -- codigo do pais (padrao Brasil, 55) + numero -- pra
    evitar o erro comum de esquecer o codigo do pais na frente."""
    codigo = re.sub(r"\D", "", form.get("codigo_pais", ""))
    numero = re.sub(r"\D", "", form.get("numero_telefone", ""))
    return codigo + numero


# DDIs dos paises atendidos, pra `_split_phone` reconhecer o prefixo
# certo ao reabrir um telefone ja salvo -- ampliar conforme novos paises
# da America do Sul entrarem (ver `countries.py`).
_DDI_CONHECIDOS = ["55", "56"]  # Brasil, Chile


def _split_phone(telefone):
    """Separa um telefone ja salvo (so digitos) em (codigo_pais, numero)
    pra preencher as duas caixas ao reabrir o formulario -- tenta cada
    DDI conhecido (mais longo primeiro), Brasil (55) como ultimo recurso
    se nenhum bater. Numero de um pais nao listado ainda funciona, so
    aparece inteiro na caixa do numero pra conferir/ajustar manualmente."""
    for ddi in sorted(_DDI_CONHECIDOS, key=len, reverse=True):
        if telefone.startswith(ddi) and len(telefone) > 10:
            return ddi, telefone[len(ddi):]
    return "55", telefone


@app.route("/admin/users/create", methods=["POST"])
@aba_required("usuarios")
def admin_create_user():
    username = request.form.get("username", "").strip()
    email = request.form.get("email", "").strip()
    telefone = _telefone_from_form(request.form)
    nivel = request.form.get("nivel", "usuario")
    if nivel == "master" and current_user.username != ALAN_MAURO_USERNAME:
        nivel = "admin"
    if _RANK_NIVEL.get(nivel, 0) > _rank_atual():
        nivel = "usuario"
    if not username:
        flash("Usuário é obrigatório.", "error")
    elif not _is_valid_email(email):
        flash("Informe um email válido.", "error")
    elif not _is_valid_phone(telefone):
        flash("Informe um número de telefone válido, com código do país (ex.: 5511999999999).", "error")
    elif models.get_user_by_username(username):
        flash("Já existe um usuário com esse nome.", "error")
    else:
        models.create_user(
            username, models.DEFAULT_PASSWORD, nivel != "usuario", email=email, telefone=telefone,
            is_master=nivel == "master",
        )
        # Fazendas e data de inicio ja' no cadastro (pedido do Alan, 23/11/2026): cada fazenda marcada fica
        # liberada e a pessoa recebe o relatorio dela (igual "Ligar" em Gerenciar Fazendas).
        novo_id = models.get_user_by_username(username)["id"]
        validos = {s["id"] for s in models.get_all_sites()}
        ids = [i for i in (request.form.getlist("site_ids", type=int)) if i in validos]
        if ids:
            models.set_user_permissions(novo_id, ids)
            models.set_user_report_permissions(novo_id, ids)
        desde = (request.form.get("dados_desde") or "").strip()
        if desde and current_user.is_master and nivel != "master":
            try:
                models.set_user_dados_desde(novo_id, datetime.strptime(desde, "%Y-%m-%d").date().isoformat())
            except ValueError:
                pass
        flash(
            f"Usuario '{username}' criado com a senha padrao '{models.DEFAULT_PASSWORD}' -- "
            "avise a pessoa pra trocar assim que entrar (botao 'Trocar senha' no menu). "
            "Nao esqueca de marcar quais fazendas ela recebe relatorio na coluna "
            "'Receber relatorios' -- o numero cadastrado ja fica pronto pra receber.",
            "success",
        )
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/editar", methods=["GET", "POST"])
@master_required
def admin_edit_user(user_id):
    user_row = models.get_user_by_id(user_id)
    if not user_row:
        abort(404)
    if request.method == "POST":
        action = request.form.get("action")
        email = request.form.get("email", "").strip()
        telefone = _telefone_from_form(request.form)
        nivel = request.form.get("nivel", _nivel_acesso(user_row))
        if current_user.username != ALAN_MAURO_USERNAME and (nivel == "master") != bool(user_row["is_master"]):
            nivel = _nivel_acesso(user_row)  # so' o Alan da' ou tira o Master
        if user_row["username"] == ALAN_MAURO_USERNAME:
            nivel = "master"
        error = None
        if str(user_id) == current_user.id and nivel != _nivel_acesso(user_row):
            error = "Voce nao pode mudar o seu proprio nivel de acesso."
        elif not _is_valid_email(email):
            error = "Informe um email valido."
        elif not _is_valid_phone(telefone):
            error = "Informe um numero de telefone valido, com codigo do pais (ex.: 5511999999999)."
        if error:
            if request.headers.get("X-Autosave") == "1":
                return {"ok": False, "message": error}
            flash(error, "error")
            codigo_pais, numero_telefone = _split_phone(telefone)
            return render_template(
                "admin_edit_user.html", user=user_row, email=email,
                codigo_pais=codigo_pais, numero_telefone=numero_telefone, nivel=nivel,
                niveis=NIVEIS_ACESSO,
            )
        models.set_user_contato(user_id, email, telefone, is_admin=nivel != "usuario", is_master=nivel == "master")
        return _save_response(f"Cadastro de '{user_row['username']}' atualizado.", "admin_users")
    codigo_pais, numero_telefone = _split_phone(user_row["telefone"] or "")
    return render_template(
        "admin_edit_user.html", user=user_row, email=user_row["email"] or "",
        codigo_pais=codigo_pais, numero_telefone=numero_telefone, nivel=_nivel_acesso(user_row),
        niveis=NIVEIS_ACESSO,
    )


@app.route("/admin/users/<int:user_id>/dados-desde", methods=["POST"])
@master_required
def admin_user_dados_desde(user_id):
    user_row = models.get_user_by_id(user_id)
    if not user_row:
        abort(404)
    if user_row["is_master"]:
        return _save_response("Master sempre vê todos os dados.", "admin_users", ok=False)
    texto = request.form.get("dados_desde", "").strip()
    data_iso = None
    if texto:
        try:
            data_iso = datetime.strptime(texto, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return _save_response("Data inválida.", "admin_users", ok=False)
    models.set_user_dados_desde(user_id, data_iso)
    msg = (f"'{user_row['username']}' vê os dados a partir de {models.fmt_data_br(data_iso)}." if data_iso
           else f"'{user_row['username']}' vê todo o histórico.")
    return _save_response(msg, "admin_users")


@app.route("/admin/users/<int:user_id>/reset-password", methods=["POST"])
@aba_required("usuarios")
def admin_reset_password(user_id):
    user_row = models.get_user_by_id(user_id)
    if not user_row:
        abort(404)
    if user_row["is_master"] and current_user.username != ALAN_MAURO_USERNAME:
        flash("Só o Alan Mauro pode redefinir a senha de um usuário Master.", "error")
        return redirect(url_for("admin_users"))
    if _RANK_NIVEL[_nivel_acesso(user_row)] > _rank_atual():
        flash("Você não pode redefinir a senha de um usuário com nível acima do seu.", "error")
        return redirect(url_for("admin_users"))
    models.set_user_password(user_id, models.DEFAULT_PASSWORD)
    flash(f"Senha de '{user_row['username']}' redefinida para '{models.DEFAULT_PASSWORD}'.", "success")
    return redirect(url_for("admin_users"))


@app.route("/trocar-senha", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        atual = request.form.get("senha_atual", "")
        nova = request.form.get("senha_nova", "")
        confirmar = request.form.get("senha_confirmar", "")
        user_row = models.get_user_by_id(int(current_user.id))
        if not check_password_hash(user_row["password_hash"], atual):
            erro = "Senha atual incorreta."
        elif not nova or len(nova) < 6:
            erro = "A nova senha precisa ter pelo menos 6 caracteres."
        elif nova != confirmar:
            erro = "A confirmação não bate com a nova senha."
        else:
            erro = None
            models.set_user_password(int(current_user.id), nova)
        # Salvando sozinho (X-Autosave): responde JSON e a tela fica onde esta' (pedido do Alan, 24/11/2026).
        if request.headers.get("X-Autosave") == "1":
            return {"ok": not erro, "message": erro or "Senha alterada."}
        if not erro:
            flash("Senha alterada com sucesso.", "success")
            return redirect(_inicio_equipe())
        flash(erro, "error")
    return render_template("change_password.html")


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@aba_required("usuarios")
def admin_delete_user(user_id):
    user_row = models.get_user_by_id(user_id)
    if str(user_id) == current_user.id:
        flash("Você não pode excluir o próprio usuário logado.", "error")
    elif user_row and user_row["is_master"] and current_user.username != ALAN_MAURO_USERNAME:
        flash("Só o Alan Mauro pode excluir um usuário Master.", "error")
    elif user_row and _RANK_NIVEL[_nivel_acesso(user_row)] > _rank_atual():
        flash("Você não pode excluir um usuário com nível acima do seu.", "error")
    else:
        models.delete_user(user_id)
        flash("Usuário excluído.", "success")
    return redirect(url_for("admin_users"))


EXCEL_EXPORT_DIR = os.environ.get("EXCEL_EXPORT_DIR", r"C:\Users\AlanMauro\OneDrive\OneAgro\Relatorios Site")


def _save_export_copy_local(conteudo, filename):
    """Salva uma copia do Excel exportado direto numa pasta do
    computador (dentro do OneDrive, que sincroniza sozinho) -- so tenta
    isso rodando local no Windows (onde `EXCEL_EXPORT_DIR` de fato
    existe); no site hospedado (Railway/Linux) esse caminho nao existe
    de verdade, entao nem tenta -- o download pelo navegador continua
    funcionando do mesmo jeito nos dois casos."""
    if not Path(POWERSHELL_EXE).exists():
        return None
    try:
        export_dir = Path(EXCEL_EXPORT_DIR)
        export_dir.mkdir(parents=True, exist_ok=True)
        destino = export_dir / filename
        destino.write_bytes(conteudo)
        return destino
    except OSError:
        return None


@app.route("/admin/acessos", methods=["GET", "POST"])
@master_required
def admin_acessos():
    """Aba Acessos (so' Master): quais abas do menu Configuracoes cada
    nivel (Administrador / Usuario) ve -- ver `ABAS_CONFIG`."""
    if request.method == "POST":
        validas = {c for c, _r, _e in ABAS_CONFIG}
        novo = {
            nivel: sorted(c for c in request.form.getlist(f"abas_{nivel}") if c in validas)
            for nivel in ACESSOS_PADRAO
        }
        novo["_com_mapa"] = True
        models.set_setting(_ACESSOS_KEY, json.dumps(novo))
        g._acessos_por_nivel = None
        return _save_response("Acessos atualizados.", "admin_acessos")
    return render_template(
        "admin_acessos.html", abas=ABAS_CONFIG, acessos=_acessos_por_nivel(),
        niveis=[("admin", NIVEIS_ACESSO["admin"]), ("usuario", NIVEIS_ACESSO["usuario"])],
    )


@app.route("/admin/fazendas-ocultas")
@master_required
def fazendas_ocultas():
    """Fazendas que nao aparecem normalmente: desativadas (somem do site
    inteiro, ver `save_site_ativo`) e sem leitura ha mais de
    DADOS_BLOQUEIO_DIAS (doencas escondidas, relatorio so' de clima). Cada
    uma com botao Reativar -- so' pro Alan."""
    translations = _load_translations()
    desativadas = models.get_deactivated_site_names()
    virtual_clima = {vf["site_name"] for vf in models.get_all_virtual_farms() if vf.get("tipo") == "clima"}
    liberados = _bloqueios_liberados()
    sem_leitura = []
    for site in sorted((set(read_sites()) | models.virtual_farm_site_names()) - desativadas - virtual_clima):
        cards = _resolve_site_cards(site, translations)
        dias = _dias_sem_leitura(cards)
        if _nivel_dados_defasados(dias) != "bloqueado":
            continue
        ultima = max(c["data"] for c in cards)
        sem_leitura.append({
            "site": site, "nome": _nome_exibicao(site), "dias": dias,
            "ultima_leitura": models.fmt_data_br(ultima),
            "reativada": bool(liberados.get(site)) and ultima <= liberados[site],
        })
    desativadas_lista = sorted(({"site": s, "nome": _nome_exibicao(s)} for s in desativadas), key=lambda d: _ordem_fazenda(d["site"]))
    sem_leitura.sort(key=lambda d: (_ordem_fazenda(d["site"]), d["dias"]))
    return render_template("fazendas_ocultas.html", desativadas=desativadas_lista, sem_leitura=sem_leitura,
                           dias_bloqueio=DADOS_BLOQUEIO_DIAS)


@app.route("/admin/fazendas-ocultas/reativar", methods=["POST"])
@master_required
def reativar_fazenda_oculta():
    site = request.form.get("site_name", "")
    motivo = request.form.get("motivo")
    if motivo == "desativada":
        models.set_site_ativo(site, True)
        flash(f"'{_nome_exibicao(site)}' reativada -- volta a aparecer em todas as telas.", "success")
    elif motivo in ("sem_leitura", "bloquear"):
        liberados = dict(_bloqueios_liberados())
        if motivo == "sem_leitura":
            cards = _resolve_site_cards(site, _load_translations())
            if cards:
                liberados[site] = max(c["data"] for c in cards)
            flash(f"'{_nome_exibicao(site)}' reativada -- doenças e recomendações voltam a aparecer "
                  "(ate' chegar leitura nova do BioScout).", "success")
        else:
            liberados.pop(site, None)
            flash(f"'{_nome_exibicao(site)}' bloqueada de novo (só clima, sem doenças).", "success")
        models.set_setting(_BLOQUEIO_LIBERADO_KEY, json.dumps(liberados))
    return redirect(url_for("fazendas_ocultas"))


@app.route("/admin/exportar")
@master_required
def admin_exportar():
    """Pagina "Exportar" -- download do Excel completo (ver
    `admin_exportar_download`) e o historico de envios de WhatsApp dos
    ultimos 7 dias (filtros de fazenda/so-falhas). Quem recebe fica na aba
    Envios e o registro de fungicidas por cultura na Biblioteca de
    fungicidas (e no Excel) -- tirados daqui pra nao repetir. So'
    usuario Master tem acesso."""
    status = _status_google_drive()
    if status.get("andamento") and status.get("inicio"):
        # Servidor reiniciado no meio do envio: depois de 2 h nao mostra mais "em andamento".
        try:
            if _agora_cuiaba_dt().replace(tzinfo=None) - datetime.fromisoformat(status["inicio"]).replace(tzinfo=None) \
                    > timedelta(hours=2):
                status["andamento"] = False
        except ValueError:
            pass
    drive = {
        "configurado": google_drive.configurado(), "conectado": _google_drive_conectado(),
        "client_id": bool(google_drive.CLIENT_ID), "client_secret": bool(google_drive.CLIENT_SECRET),
        "email": models.get_setting("gdrive_email") or "", "status": status, "hora": _hora_google_drive(),
        "pasta": google_drive.PASTA_RAIZ, "subpastas": google_drive.SUBPASTAS, "redirect_uri": _google_drive_redirect_uri(),
    }
    return render_template("admin_exportar.html", drive=drive)


def _google_drive_redirect_uri():
    return url_for("google_drive_retorno", _external=True,
                   _scheme="http" if request.host.split(":")[0] in ("127.0.0.1", "localhost") else "https")


@app.route("/admin/google-drive/conectar")
@master_required
def google_drive_conectar():
    if not google_drive.configurado():
        flash("Falta colocar GOOGLE_DRIVE_CLIENT_ID e GOOGLE_DRIVE_CLIENT_SECRET nas variáveis do Railway.", "error")
        return redirect(url_for("admin_exportar"))
    session["gdrive_state"] = secrets.token_urlsafe(24)
    return redirect(google_drive.url_autorizacao(_google_drive_redirect_uri(), session["gdrive_state"]))


@app.route("/admin/google-drive/retorno")
@master_required
def google_drive_retorno():
    """Volta do login do Google: troca o codigo pela autorizacao permanente e confere a pasta."""
    if request.args.get("error"):
        if session.pop("gmail_state", None):
            flash("Conexão do e-mail cancelada.", "error")
            return redirect(url_for("admin_whatsapp"))
        flash("Conexão com o Google Drive cancelada.", "error")
        return redirect(url_for("admin_exportar"))
    estado_email = session.pop("gmail_state", None)
    if estado_email and request.args.get("state") == estado_email:
        return _gmail_retorno()
    state = session.pop("gdrive_state", None)
    if not state or request.args.get("state") != state or not request.args.get("code"):
        flash("Não foi possível conectar o Google Drive -- tente de novo.", "error")
        return redirect(url_for("admin_exportar"))
    try:
        resp = google_drive.trocar_codigo(request.args["code"], _google_drive_redirect_uri())
        email = google_drive.email_da_conta(resp["access_token"])
        google_drive.pastas(resp["access_token"])
    except google_drive.ErroDrive as e:
        flash(f"Não foi possível conectar o Google Drive: {e}", "error")
        return redirect(url_for("admin_exportar"))
    models.set_setting("gdrive_refresh_token", resp["refresh_token"])
    models.set_setting("gdrive_email", email)
    flash(f"Google Drive conectado ({email}). Os relatórios vão para a pasta {google_drive.PASTA_RAIZ} todo dia às "
          f"{_hora_google_drive()}:00.", "success")
    return redirect(url_for("admin_exportar"))


# E-mail da recuperacao de senha pelo Gmail / Google Workspace (pedido do Alan, 26/11/2026): usa o mesmo cliente OAuth
# e o MESMO endereco de retorno do Google Drive (ja' autorizado no Google Cloud); so' o escopo de enviar e-mail.
@app.route("/admin/email/conectar", methods=["POST"])
@master_required
def gmail_conectar():
    if not google_drive.configurado():
        flash("Falta colocar GOOGLE_DRIVE_CLIENT_ID e GOOGLE_DRIVE_CLIENT_SECRET nas variáveis do Railway.", "error")
        return redirect(url_for("admin_whatsapp"))
    session["gmail_state"] = secrets.token_urlsafe(24)
    return redirect(google_drive.url_autorizacao(_google_drive_redirect_uri(), session["gmail_state"],
                                                 google_drive.ESCOPO_GMAIL))


def _gmail_retorno():
    if not request.args.get("code"):
        flash("Não foi possível conectar o e-mail -- tente de novo.", "error")
        return redirect(url_for("admin_whatsapp"))
    try:
        resp = google_drive.trocar_codigo(request.args["code"], _google_drive_redirect_uri())
        email = google_drive.email_do_token(resp["access_token"])
    except google_drive.ErroDrive as e:
        flash(f"Não foi possível conectar o e-mail: {e}", "error")
        return redirect(url_for("admin_whatsapp"))
    # O Google deixa desmarcar a permissao na tela de autorizacao -- sem ela, todo envio da' 403.
    if "gmail.send" not in (resp.get("scope") or "gmail.send"):
        google_drive.revogar(resp["refresh_token"])
        flash("O Google não deu a permissão de enviar e-mail -- conecte de novo e MARQUE a caixa \"Enviar e-mail em "
              "seu nome\" na tela de autorização.", "error")
        return redirect(url_for("admin_whatsapp"))
    models.set_setting("gmail_refresh_token", resp["refresh_token"])
    models.set_setting("gmail_email", email)
    flash(f"E-mail conectado: as senhas temporárias saem de {email}.", "success")
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/email/desconectar", methods=["POST"])
@master_required
def gmail_desconectar():
    refresh = models.get_setting("gmail_refresh_token")
    if refresh:
        google_drive.revogar(refresh)
    models.set_setting("gmail_refresh_token", "")
    models.set_setting("gmail_email", "")
    flash("E-mail desconectado.", "success")
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/email/teste", methods=["POST"])
@master_required
def gmail_teste():
    para = request.form.get("para", "").strip()
    if not _is_valid_email(para):
        flash("Informe um e-mail válido para o teste.", "error")
        return redirect(url_for("admin_whatsapp"))
    ok, msg = email_envio.enviar(para, "OneAgro App - teste de e-mail",
                                 "Teste do OneAgro App -- se você recebeu este e-mail, a recuperação de senha por "
                                 "e-mail está funcionando.\n\nOneAgro")
    if not ok and "insufficient authentication scopes" in msg:
        msg = ("a conta conectada não deu a permissão de enviar e-mail. Clique em Desconectar, conecte de novo e marque "
               "a caixa \"Enviar e-mail em seu nome\" na tela do Google.")
    flash(f"E-mail de teste enviado para {para}." if ok else f"Falha ao enviar o e-mail de teste: {msg}",
          "success" if ok else "error")
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/google-drive/desconectar", methods=["POST"])
@master_required
def google_drive_desconectar():
    refresh = models.get_setting("gdrive_refresh_token")
    if refresh:
        google_drive.revogar(refresh)
    models.set_setting("gdrive_refresh_token", "")
    models.set_setting("gdrive_email", "")
    flash("Google Drive desconectado. Os relatórios não vão mais para o Drive.", "success")
    return redirect(url_for("admin_exportar"))


@app.route("/admin/google-drive/enviar-agora", methods=["POST"])
@master_required
def google_drive_enviar_agora():
    if not _google_drive_conectado():
        flash("Conecte o Google Drive primeiro.", "error")
    elif _trava_google_drive.locked():
        flash("O envio para o Google Drive já está em andamento.", "success")
    else:
        _google_drive_em_segundo_plano()
        flash("Envio para o Google Drive começou. Atualize a página em alguns minutos para ver o resultado.", "success")
    return redirect(url_for("admin_exportar"))


@app.route("/admin/estacoes-diagnostico")
@master_required
def admin_estacoes_diagnostico():
    """Amostras reais das APIs de DADOS das estacoes oficiais (INMET, DMC,
    SMN) -- so' leitura, credenciais ocultas. Existe pra' fechar o formato
    de resposta do Chile/Argentina antes de integrar (o ambiente de
    desenvolvimento nao alcanca esses servidores)."""
    estacoes_em_uso = {}
    for escolha in models.get_all_weather_station_overrides().values():
        if escolha["codigo"] and escolha["codigo"] != INTERPOLACAO_SENTINEL:
            estacoes_em_uso.setdefault(escolha["country_code"], escolha["codigo"])
    hoje = _hoje_cuiaba()
    verificacao = []
    for site in sorted(_coords_all(), key=_ordem_fazenda):
        escolha = models.get_all_weather_station_overrides().get(site)
        if not escolha or escolha["country_code"] not in ("BR", "CL", "AR"):
            continue
        estacao = _estacao_oficial_do_site(site)
        linha = {"fazenda": _nome_exibicao(site), "pais": escolha["country_code"], "escolhida": escolha["codigo"],
                 "usada": estacao[1] if estacao else "-", "horas": "-", "ultima": "-", "previsao": "-"}
        if estacao:
            fonte = weather_forecast.fonte_estacao(estacao[0], estacao[1])
            if fonte:
                linha["usada"] = f"{estacao[1]} ({fonte})"
        if estacao:
            por_dia = weather_forecast.horas_estacao_por_dia(*estacao, (hoje - timedelta(days=3)).isoformat(), hoje.isoformat())
            ultimas = weather_forecast.ultimas_24h_estacao(*estacao)
            linha["horas"] = sum(len(h) for h in por_dia.values())
            linha["ultima"] = f"{ultimas[-1]['hora']} -- {ultimas[-1]['temp']} C, {ultimas[-1]['umidade']}%" if ultimas else "-"
            linha["previsao"] = len(weather_forecast.previsao_estacao(estacao[0], estacao[1])) if estacao[0] == "AR" else "Open-Meteo"
        verificacao.append(linha)
    return render_template(
        "admin_estacoes_diagnostico.html", amostras=estacoes_dados.diagnostico(estacoes_em_uso),
        verificacao=verificacao, erro_clima=weather_forecast.ultimo_erro,
    )


@app.route("/admin/exportar/download")
@master_required
def admin_exportar_download():
    """Relatorio Excel com o maximo de informacao possivel do site --
    usuarios/subordinados, cadastro de fazendas (pais/estacao/nome de
    exibicao), Fazendas/Manejo das 3 safras, doencas (traducao/
    germinacao/culturas/paises), culturas, leituras atuais, WhatsApp
    (historico/destinatarios/agenda), fungicidas (biblioteca completa) e
    relatorio diario de clima (ver `export_excel.build_workbook`) --
    botao "Baixar Excel completo" na pagina `admin_exportar`."""
    buffer = export_excel.build_workbook(completar_clima=_completar_clima_horario)
    filename = _nome_arquivo("Exportacao", "xlsx", com_hora=True)
    conteudo = buffer.getvalue()
    destino = _save_export_copy_local(conteudo, filename)
    if destino:
        flash(f"Cópia também salva em {destino}.", "success")
    return send_file(
        buffer, as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _restaurar_backup_enviado(arquivo):
    """Confere e carrega o .db.gz/.db enviado no banco do QAP. Devolve a
    mensagem de erro, ou None se restaurou."""
    conteudo = arquivo.read() if arquivo else b""
    if conteudo[:2] == b"\x1f\x8b":
        try:
            conteudo = gzip.decompress(conteudo)
        except OSError:
            conteudo = b""
    if not conteudo.startswith(b"SQLite format 3\x00"):
        return "Arquivo invalido -- use o .db.gz do botao \"Baixar backup do banco\" (Gerenciar Exportações) da produção."
    with tempfile.TemporaryDirectory() as pasta:
        caminho = Path(pasta) / "restaurar.db"
        caminho.write_bytes(conteudo)
        conn = sqlite3.connect(caminho)
        try:
            integro = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            tem_usuarios = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
            ).fetchone() is not None
        except sqlite3.DatabaseError:
            integro = tem_usuarios = False
        finally:
            conn.close()
        if not (integro and tem_usuarios):
            return "O arquivo nao e' um backup valido do OneAgro (banco corrompido ou sem usuarios)."
        models.restaurar_banco(caminho)
    return None


@app.route("/admin/restaurar-backup", methods=["GET", "POST"])
@master_required
def admin_restaurar_backup():
    """So' no QAP: carrega o arquivo do "Baixar backup do banco" da
    producao (.db.gz ou .db) no banco do ambiente de teste. No site de
    verdade a rota nem existe (404)."""
    if not AMBIENTE_QAP:
        abort(404)
    if request.method == "POST":
        erro = _restaurar_backup_enviado(request.files.get("arquivo"))
        if erro:
            flash(erro, "error")
            return redirect(url_for("admin_restaurar_backup"))
        logout_user()  # o id do usuario logado pode ser outro no banco restaurado
        flash("Backup restaurado no QAP. Entre de novo com o seu usuário e senha da produção.", "success")
        return redirect(url_for("login"))
    return render_template("admin_restaurar_backup.html")


def _qap_sem_master():
    return AMBIENTE_QAP and not models.existe_master()


@app.context_processor
def _inject_qap_sem_master():
    return {"qap_sem_master": _qap_sem_master() if request.endpoint == "login" else False}


@app.route("/qap/primeiro-acesso", methods=["GET", "POST"])
def qap_primeiro_acesso():
    """QAP recem-criado (banco vazio, ninguem consegue entrar): carrega o
    backup da producao sem login. So' existe no QAP e so' enquanto o banco
    nao tiver nenhum Master -- depois da 1a restauracao, some."""
    if not _qap_sem_master():
        abort(404)
    if request.method == "POST":
        erro = _restaurar_backup_enviado(request.files.get("arquivo"))
        if erro:
            flash(erro, "error")
            return redirect(url_for("qap_primeiro_acesso"))
        flash("Backup restaurado no QAP. Entre com o seu usuário e senha da produção.", "success")
        return redirect(url_for("login"))
    return render_template("admin_restaurar_backup.html", primeiro_acesso=True)


@app.route("/admin/exportar/backup")
@master_required
def admin_exportar_backup():
    """Copia do banco inteiro (.db compactado em .gz) pra guardar fora do
    servidor -- o backup diario automatico fica no mesmo volume do banco."""
    with tempfile.TemporaryDirectory() as pasta:
        copia = Path(pasta) / "banco.db"
        models.copiar_banco(copia)
        conteudo = gzip.compress(copia.read_bytes())
    filename = _nome_arquivo("Backup", "db.gz", com_hora=True)
    return send_file(io.BytesIO(conteudo), as_attachment=True, download_name=filename, mimetype="application/gzip")


@app.route("/admin/whatsapp")
@master_required
def admin_whatsapp():
    """Conexao do WhatsApp SO' pra recuperar senha (pedido do Alan, 26/11/2026): QR code/codigo de pareamento,
    teste e trocar numero."""
    return render_template("admin_whatsapp.html", status=whatsapp.get_status(),
                           gmail_email=models.get_setting("gmail_email") or "",
                           google_ok=google_drive.configurado(), smtp_ok=email_envio._smtp_configurado(),
                           log_recuperacao=json.loads(models.get_setting(_LOG_RECUPERACAO) or "[]"))


@app.route("/admin/whatsapp/status")
@master_required
def admin_whatsapp_status():
    """JSON puro pra tela atualizar sozinha (QR code/status de conexao)
    sem precisar recarregar a pagina inteira."""
    return whatsapp.get_status()


@app.route("/admin/whatsapp/pair-code", methods=["POST"])
@master_required
def admin_whatsapp_pair_code():
    phone = request.form.get("phone", "")
    ok, resultado = whatsapp.request_pairing_code(phone)
    return {"ok": ok, "code": resultado if ok else None, "error": None if ok else resultado}


@app.route("/admin/whatsapp/test", methods=["POST"])
@master_required
def admin_whatsapp_test():
    phone = _telefone_from_form(request.form)
    texto = (
        "Teste do OneAgro App -- se você recebeu esta mensagem, a recuperação de senha "
        "por WhatsApp está funcionando."
    )
    ok, mensagem = whatsapp.send_whatsapp(phone, texto)
    return _save_response(
        f"Mensagem de teste enviada para {phone}." if ok else f"Falha ao enviar teste: {mensagem}",
        "admin_whatsapp", ok=ok,
    )


@app.route("/admin/whatsapp/limpar-chaves", methods=["POST"])
@master_required
def admin_whatsapp_limpar_chaves():
    ok, msg = whatsapp.limpar_chaves()
    flash(f"Chaves das conversas renovadas ({msg}). A próxima mensagem já sai com a criptografia nova." if ok
          else f"Não foi possível renovar as chaves: {msg}", "success" if ok else "error")
    return redirect(url_for("admin_whatsapp"))


@app.route("/admin/whatsapp/reset", methods=["POST"])
@master_required
def admin_whatsapp_reset():
    """Desconecta o numero atual pra poder conectar outro (ex.: trocar o
    WhatsApp corporativo) -- limpa a sessao salva no whatsapp-bridge e
    gera um QR code novo."""
    ok, mensagem = whatsapp.reset_session()
    return _save_response(
        "Numero desconectado -- escaneie o novo QR code pra conectar outro." if ok else f"Falha ao desconectar: {mensagem}",
        "admin_whatsapp", ok=ok,
    )


@app.route("/webhooks/whatsapp", methods=["GET", "POST"])
def whatsapp_webhook():
    """Webhook da API oficial da Meta (pedido do Alan, 13/11/2026). GET = verificacao do painel
    (hub.verify_token = WHATSAPP_CLOUD_WEBHOOK_VERIFY_TOKEN, devolve hub.challenge). POST = avisos
    assinados com o APP_SECRET: status de cada mensagem (entregue/lido/falhou, marca a linha do
    historico de envios) e mensagens que os clientes mandaram (tela Gerenciar WhatsApp)."""
    if request.method == "GET":
        token = whatsapp_cloud_api.WEBHOOK_VERIFY_TOKEN
        if token and request.args.get("hub.mode") == "subscribe" and secrets.compare_digest(
                request.args.get("hub.verify_token", ""), token):
            return request.args.get("hub.challenge", ""), 200
        abort(403)
    corpo = request.get_data()
    if not whatsapp_cloud_api.assinatura_valida(corpo, request.headers.get("X-Hub-Signature-256", "")):
        abort(403)
    dados = request.get_json(silent=True) or {}
    for entrada in dados.get("entry") or []:
        for mudanca in entrada.get("changes") or []:
            valor = mudanca.get("value") or {}
            for st in valor.get("statuses") or []:
                erro = "; ".join(e.get("title") or e.get("message") or "" for e in st.get("errors") or []) or None
                if st.get("id") and st.get("status"):
                    models.atualizar_status_meta(st["id"], st["status"], erro)
            nomes = {c.get("wa_id"): ((c.get("profile") or {}).get("name") or "") for c in valor.get("contacts") or []}
            for msg in valor.get("messages") or []:
                texto = ((msg.get("text") or {}).get("body") or (msg.get("button") or {}).get("text")
                         or f"[{msg.get('type', 'mensagem')}]")
                models.registrar_whatsapp_recebida(msg.get("from"), nomes.get(msg.get("from"), ""), texto[:1000])
    return jsonify(ok=True)


@app.route("/webhooks/umbler", methods=["POST"])
def umbler_webhook():
    """Webhook da Umbler Talk (pedido do Alan, 13/11/2026; cadastrado no painel da Umbler, evento
    Mensagem). A Umbler nao assina o aviso: a URL leva ?token=UMBLER_TALK_WEBHOOK_TOKEN. Estado de cada
    mensagem enviada (entregue/lido/falhou) marca a linha do historico de envios; mensagem do contato
    vai pra lista da tela Gerenciar WhatsApp."""
    token = whatsapp_umbler.WEBHOOK_TOKEN
    if not token or not secrets.compare_digest(request.args.get("token", ""), token):
        abort(403)
    atualizacoes, recebidas = whatsapp_umbler.ler_evento(request.get_json(silent=True) or {})
    for mid, estado, erro in atualizacoes:
        models.atualizar_status_meta(mid, estado, erro)
    for telefone, nome, texto in recebidas:
        models.registrar_whatsapp_recebida(telefone, nome, texto)
    return jsonify(ok=True)


@app.route("/admin/users/<int:user_id>/permissions", methods=["GET", "POST"])
@aba_required("usuarios")
def admin_user_permissions(user_id):
    user_row = models.get_user_by_id(user_id)
    if not user_row:
        abort(404)
    if request.method == "POST":
        selected_ids = {int(v) for v in request.form.getlist("site_ids")}
        models.set_user_permissions(user_id, selected_ids)
        return _save_response(f"Permissões de '{user_row['username']}' atualizadas.", "admin_users")
    all_sites = sorted(models.get_all_sites(), key=lambda s: _ordem_fazenda(s["site_name"]))
    permitted_ids = models.get_user_permitted_site_ids(user_id)
    return render_template(
        "admin_permissions.html", user=user_row, sites=all_sites, permitted_ids=permitted_ids
    )


@app.route("/admin/users/<int:user_id>/relatorios", methods=["GET", "POST"])
@aba_required("usuarios")
def admin_user_reports(user_id):
    user_row = models.get_user_by_id(user_id)
    if not user_row:
        abort(404)
    if request.method == "POST":
        selected_ids = {int(v) for v in request.form.getlist("site_ids")}
        models.set_user_report_permissions(user_id, selected_ids)
        return _save_response(
            f"Fazendas que '{user_row['username']}' recebe relatorio de WhatsApp foram atualizadas.", "admin_users"
        )
    all_sites = sorted(models.get_all_sites(), key=lambda s: _ordem_fazenda(s["site_name"]))
    report_ids = models.get_user_report_site_ids(user_id)
    return render_template(
        "admin_report_permissions.html", user=user_row, sites=all_sites, report_ids=report_ids
    )


@app.route("/admin/users/<int:user_id>/subordinados", methods=["GET", "POST"])
@aba_required("usuarios")
def admin_user_subordinados(user_id):
    """Subordinados (aba Usuarios) -- contatos leves (nome + telefone, sem
    login) ligados a um usuario "dono", cada um recebendo relatorio de
    WhatsApp de um subconjunto das fazendas que o proprio dono ja recebe
    (`user_report_permissions`) -- pensado pra dividir uma equipe de
    campo do mesmo proprietario entre fazendas diferentes."""
    user_row = models.get_user_by_id(user_id)
    if not user_row:
        abort(404)

    if request.method == "POST":
        form_id = request.form.get("form_id")
        if form_id == "add":
            nome = request.form.get("nome", "").strip()
            numero = re.sub(r"\D", "", request.form.get("numero_telefone", ""))
            codigo = re.sub(r"\D", "", request.form.get("codigo_pais", "")) or "55"
            if not nome or not numero:
                flash("Nome e telefone são obrigatórios para adicionar um subordinado.", "error")
            else:
                models.create_subordinado(user_id, nome, codigo + numero)
                flash(f"Subordinado '{nome}' adicionado.", "success")
            return redirect(url_for("admin_user_subordinados", user_id=user_id))

        if form_id == "delete":
            sub_id = int(request.form.get("subordinado_id"))
            models.delete_subordinado(sub_id)
            return _save_response("Subordinado excluido.", "admin_user_subordinados", user_id=user_id)

        # form_id == "save" (padrao) -- salva nome/telefone/fazendas de
        # todos os subordinados listados na tela de uma vez (autosave).
        # DDI e numero (DDD + numero) sao lidos do formulario, por linha.
        ids = [int(v) for v in request.form.getlist("subordinado_id")]
        nomes = request.form.getlist("nome")
        for idx, sub_id in enumerate(ids):
            nome = nomes[idx].strip() if idx < len(nomes) else ""
            numero = re.sub(r"\D", "", request.form.get(f"numero_telefone__{sub_id}", ""))
            codigo = re.sub(r"\D", "", request.form.get(f"codigo_pais__{sub_id}", "")) or "55"
            if not nome or not numero:
                continue
            models.update_subordinado(sub_id, nome, codigo + numero)
            site_ids = {int(v) for v in request.form.getlist(f"site_ids__{sub_id}")}
            models.set_subordinado_report_sites(sub_id, site_ids)
            models.set_subordinado_whatsapp_pausado(sub_id, request.form.get(f"whatsapp_pausado__{sub_id}") == "1")
        return _save_response("Subordinados atualizados.", "admin_user_subordinados", user_id=user_id)

    owner_report_ids = models.get_user_report_site_ids(user_id)
    all_sites = sorted(models.get_all_sites(), key=lambda s: _ordem_fazenda(s["site_name"]))
    owner_sites = [s for s in all_sites if s["id"] in owner_report_ids]
    subordinados = models.get_owner_subordinados(user_id)
    for sub in subordinados:
        sub["codigo_pais"], sub["numero_telefone"] = _split_phone(sub["telefone"])
    return render_template(
        "admin_subordinados.html", user=user_row, owner_sites=owner_sites, subordinados=subordinados,
    )


# --- App de celular: clientes pagantes (planos/assinatura) ------------------
# Cliente (`users.is_cliente=1`) se cadastra sozinho em /cadastro, paga a
# assinatura no Asaas (ver asaas.py) e so' enxerga a area /app: marca suas
# lavouras no mapa e ve, por ponto, o que o plano dele libera -- esporos
# ESTIMADOS por interpolacao das fazendas reais no raio do plano (nunca o
# nome nem o dado bruto de uma fazenda real), clima, risco de infeccao e
# recomendacao de fungicida. Planos e precos sao do Master (/admin/planos).
# O app Android/iOS (pasta mobile/, Capacitor) abre este mesmo site com
# "OneAgroApp" no user-agent: dentro dele nao aparece preco nem link de
# pagamento (regra das lojas -- assinatura vendida fora da loja).

_ENDPOINTS_LIVRES_CLIENTE = {
    "static", "service_worker", "index", "login", "logout", "esqueci_senha",
    "definir_nova_senha", "planos_publico", "politica_privacidade", "login_google", "login_google_retorno", "cadastro", "solicitar_acesso", "verificar_usuario_cadastro", "asaas_webhook",
}
_CPF_CNPJ_RE = re.compile(r"\D")


def _no_app_loja():
    return "OneAgroApp" in (request.user_agent.string or "")


@app.context_processor
def _inject_no_app_loja():
    return {
        "no_app_loja": _no_app_loja() if request else False,
        "gerado_em": _agora_cuiaba_dt().strftime("%d/%m %H:%M"),
    }


# Abas do site que o plano do cliente pode liberar (recursos "site_*" em
# models.RECURSOS_PLANO, pedido do Alan, 31/10/2026). Nelas o cliente ve so'
# as fazendas liberadas pra ele, igual a um Usuario comum.
ABAS_SITE_CLIENTE = {
    "mapa": "site_mapa",
    "dashboard": "site_alertas",
    "graficos": "site_graficos", "graficos_dados": "site_graficos",
    "fazendas": "site_manejos", "save_farm_produtos": "site_manejos", "save_farm_plantio": "site_manejos",
    "save_farm_espacamento": "site_manejos", "save_farm_aplicacoes": "site_manejos",
    "save_farm_cultura": "site_manejos", "save_recommendations": "site_manejos", "save_produtos_folha": "site_manejos",
    "recommendations": "site_recomendacoes", "recommendations_default": "site_recomendacoes",
    "recommendation_pdf": "site_recomendacoes",
}
ABAS_SITE_MENU = [  # (recurso, rotulo, endpoint do link)
    ("site_mapa", "Mapa", "mapa"), ("site_alertas", "Alertas", "dashboard"), ("site_graficos", "Graficos", "graficos"),
    ("site_manejos", "Manejos", "fazendas"), ("site_recomendacoes", "Recomendações", "recommendations_default"),
]


def _abas_site_do_cliente():
    """Recursos "site_*" do plano do cliente logado (vazio sem plano em dia)."""
    abas = getattr(g, "_abas_site_cliente", None)
    if abas is None:
        plano, liberada, _free_ate = _acesso_cliente()
        abas = g._abas_site_cliente = {r for r in (plano or {}).get("recursos", []) if r.startswith("site_")} if liberada else set()
    return abas


@app.before_request
def _restringir_cliente():
    if not current_user.is_authenticated or not current_user.is_cliente:
        return
    endpoint = request.endpoint or ""
    if endpoint in ABAS_SITE_CLIENTE and ABAS_SITE_CLIENTE[endpoint] in _abas_site_do_cliente():
        return
    if endpoint in ("change_password", "salvar_preferencia"):
        return
    if endpoint == "graficos_dados" and _acesso_cliente()[1] and "graficos_app" in (_acesso_cliente()[0] or {}).get("recursos", []):
        return
    if not endpoint.startswith("cliente_") and endpoint not in _ENDPOINTS_LIVRES_CLIENTE:
        return redirect(url_for("cliente_home"))


@app.context_processor
def _inject_abas_site_cliente():
    if current_user.is_authenticated and getattr(current_user, "is_cliente", False):
        abas = _abas_site_do_cliente()
        return {"menu_site_cliente": [(rot, ep) for rec, rot, ep in ABAS_SITE_MENU if rec in abas],
                # Sem acesso: a barra de baixo so' tem Assinatura e Conta (pedido do Alan, 08/11/2026).
                "cliente_bloqueado": not _acesso_cliente()[1]}
    return {"menu_site_cliente": None, "cliente_bloqueado": False}


def _ve_numero_esporos():
    """Cliente so' ve o numero de esporos com o recurso "esporos_numero"
    (Premium + Estacao); os outros veem Alto/Medio/Baixo (pedido do Alan,
    08/11/2026). Equipe OneAgro sempre ve o numero."""
    if not current_user.is_authenticated or not getattr(current_user, "is_cliente", False):
        return True
    plano, liberada, _ = _acesso_cliente()
    return bool(liberada and plano and "esporos_numero" in plano.get("recursos", []))


NIVEL_ESPORO = {"Perigo": "Alto", "Atencao": "Médio"}


@app.context_processor
def _inject_esporos_numero():
    return {"esporos_numero": _ve_numero_esporos() if request else True}


@app.template_filter("valor_esporo")
def _valor_esporo(card):
    """Numero de esporos (ou "-") pra quem ve o numero; senao Alto/Medio/Baixo."""
    if not _ve_numero_esporos():
        return NIVEL_ESPORO.get(card.get("status"), "Baixo")
    return card.get("concentracao") if card.get("concentracao") is not None else "-"


def _cpf_cnpj_valido(numero):
    """Digitos verificadores de CPF (11) ou CNPJ (14) -- o Asaas recusa
    documento invalido, melhor avisar ja' no formulario."""
    if len(numero) not in (11, 14) or len(set(numero)) == 1:
        return False
    digitos = [int(c) for c in numero]
    if len(numero) == 11:
        for n in (9, 10):
            soma = sum(d * p for d, p in zip(digitos[:n], range(n + 1, 1, -1)))
            if (soma * 10 % 11) % 10 != digitos[n]:
                return False
        return True
    for n, pesos in ((12, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]), (13, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])):
        resto = sum(d * p for d, p in zip(digitos[:n], pesos)) % 11
        if (0 if resto < 2 else 11 - resto) != digitos[n]:
            return False
    return True


def _cliente_contexto():
    """(assinatura, plano, liberada) do cliente logado."""
    assinatura = models.get_assinatura(int(current_user.id))
    plano = models.get_plano(assinatura["plano_id"]) if assinatura and assinatura["plano_id"] else None
    return assinatura, plano, models.assinatura_liberada(assinatura)


def _acesso_do_cliente(user_id):
    """(plano que vale agora, liberada, free_ate) de um cliente. Plano
    pago ainda sem pagamento aprovado usa o Free ate' o fim dos 7 dias do
    cadastro (pedido do Alan, 08/11/2026); `free_ate` so' vem nesse caso.
    Nao depende de requisicao (o agendador de envios tambem usa)."""
    assinatura = models.get_assinatura(user_id)
    plano = models.get_plano(assinatura["plano_id"]) if assinatura and assinatura["plano_id"] else None
    liberada = models.assinatura_liberada(assinatura)
    free_ate = None
    if plano and not liberada and (plano["valor"] > 0 or plano.get("preco_por_area")):
        fim = models.fim_free(assinatura)
        free = models.plano_free()
        if free and fim >= _hoje_cuiaba().isoformat():
            plano, liberada, free_ate = free, True, fim
    return plano, liberada, free_ate


def _acesso_cliente():
    """`_acesso_do_cliente` do cliente logado (1x por requisicao)."""
    if getattr(g, "_acesso_cliente", None) is None:
        g._acesso_cliente = _acesso_do_cliente(int(current_user.id))
    return g._acesso_cliente


def _formatos_whatsapp_clientes():
    """{telefone: (texto, pdf)} dos clientes do app. Todo cliente com acesso recebe texto E PDF, com o mesmo
    conteudo, venha do app, do site ou do cadastro manual (pedido do Alan, 14/11/2026 -- antes o formato e o
    texto enxuto do Free dependiam do plano). Cliente sem acesso liberado nao recebe nada."""
    formatos = {}
    for c in models.get_all_clientes():
        _plano, liberada, _ = _acesso_do_cliente(c["id"])
        formato = (bool(liberada), bool(liberada))
        if c.get("telefone"):
            formatos[c["telefone"]] = formato
        # Pessoas que o cliente indicou pra receber o relatorio: mesmo formato do plano dele.
        for sub in models.get_owner_subordinados(c["id"]):
            formatos.setdefault(sub["telefone"], formato)
    return formatos


def cliente_required(view):
    """Rota da area /app que exige assinatura em dia -- sem ela, vai pra
    tela da assinatura."""
    @functools.wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_cliente:
            abort(403)
        plano, liberada, _free_ate = _acesso_cliente()
        if not liberada or not plano:
            return redirect(url_for("cliente_assinatura"))
        g.cliente_plano = plano
        return view(*args, **kwargs)
    return wrapped


def _iniciar_cobranca(user_id, plano, credito=0):
    """Cria cliente + assinatura no Asaas (1o vencimento hoje) e devolve
    o link da 1a fatura (ou None). Levanta asaas.AsaasErro. `credito` (R$,
    upgrade): descontado do total do 1o ano, dividido nas parcelas."""
    user = models.get_user_by_id(user_id)
    assinatura = models.get_assinatura(user_id)
    referencia = f"cliente:{user_id}"
    customer_id = assinatura.get("asaas_customer_id")
    if not customer_id:
        customer_id = asaas.criar_cliente(
            user["username"], assinatura["cpf_cnpj"], user["email"], user["telefone"], referencia,
        )
        models.atualizar_assinatura(user_id, asaas_customer_id=customer_id)
    # Cada cobranca do ciclo e' uma parcela do total (pedido do Alan, 08/11/2026).
    valor = plano["valor_parcela"]
    descricao = f"OneAgro Monitor - plano {plano['nome']}"
    if plano["parcelas"] > 1:
        descricao += f" - {plano['parcelas']}x de {_dinheiro(valor, plano['simbolo'])}"
    if plano["moeda"] == "USD":
        # Asaas so' cobra em reais: converte pela cotacao do dia (pedido do Alan, 07/11/2026).
        cot = cotacao.dolar()
        if not cot:
            raise asaas.AsaasErro("cotação do dólar indisponível no momento")
        valor = round(plano["valor_parcela"] * cot["valor"], 2)
        descricao += (f" (U$ {plano['valor_parcela']:.2f} x R$ {cot['valor']:.4f}, cotação de "
                      f"{models.fmt_data_br(cot['data'])})").replace(".", ",")
    max_cobrancas = None
    if credito > 0:
        # Desconto do que ja' foi pago no plano anterior (pedido do Alan, 08/11/2026):
        # o restante do 1o ano dividido nas parcelas; essa assinatura gera so' essas parcelas.
        total_brl = round(valor * plano["parcelas"], 2)
        valor = round(max(total_brl - credito, 0) / plano["parcelas"], 2)
        max_cobrancas = plano["parcelas"]
        descricao += f" - desconto de {_dinheiro(credito)} do plano anterior"
    subscription_id = asaas.criar_assinatura(
        customer_id, valor, plano["ciclo"], descricao, _hoje_cuiaba().isoformat(), referencia, max_cobrancas,
        assinatura.get("forma_pagamento"),
    )
    models.atualizar_assinatura(user_id, asaas_subscription_id=subscription_id, plano_id=plano["id"], status="pendente")
    link = None
    for pagamento in asaas.pagamentos_da_assinatura(subscription_id):
        models.registrar_pagamento(
            user_id, pagamento["id"], pagamento.get("value"), pagamento.get("status"),
            pagamento.get("dueDate"), pagamento.get("invoiceUrl"), subscription_id,
        )
        link = link or pagamento.get("invoiceUrl")
    return link


@app.route("/planos")
def planos_publico():
    return render_template("cliente_planos.html", planos=models.get_planos(apenas_ativos=True), recursos=models.RECURSOS_PLANO_CLIENTE)


@app.route("/privacidade")
def politica_privacidade():
    """Politica de Privacidade publica (pedido do Alan, 26/11/2026): o Google exige o link pra publicar o app
    da copia diaria no Google Drive."""
    return render_template("privacidade.html")


@app.route("/cadastro", methods=["GET", "POST"])
def cadastro():
    # Link antigo do cadastro com pagamento direto cai no formulario de
    # cadastro (`solicitar_acesso`).
    plano = request.args.get("plano")
    return redirect(url_for("solicitar_acesso", modalidade="plano") if plano else url_for("solicitar_acesso"))


UFS_BR = ["AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR",
          "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"]
# Grupo de culturas do cadastro (pedido do Alan, 08/11/2026), escolhido
# antes das culturas: Cereais = Soja, Milho e Algodao (preco pela area de
# Soja); Outros (ex-"Cana", trocado pelo Alan em 08/11/2026) = Cana de
# saida (pela soma das culturas dele); HF = as demais + "Outra
# cultura" (pela soma das areas).
GRUPOS_CULTURA = {"cereais": "Cereais", "hf": "HF", "outros": "Outros"}
_CEREAIS = ("soja", "milho", "algodao")


def _sem_acento_min(texto):
    return unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii").lower().strip()


def _grupos_escolhidos():
    """{cultura: tipo} escolhido na aba Doencas/Culturas (1x por requisicao)."""
    def ler():
        return {c: t for c, t in zip(models.get_culturas(), models.get_grupos_culturas()) if c and t in GRUPOS_CULTURA}
    if not has_app_context():
        return ler()
    if getattr(g, "_grupos_culturas", None) is None:
        g._grupos_culturas = ler()
    return g._grupos_culturas


def _grupo_da_cultura(nome):
    """Tipo escolhido na aba Doencas/Culturas; sem escolha, pelo nome
    (Soja/Milho/Algodao = cereais, Cana = outros, o resto = hf)."""
    if nome in _grupos_escolhidos():
        return _grupos_escolhidos()[nome]
    chave = _sem_acento_min(nome)
    if chave in _CEREAIS:
        return "cereais"
    if chave.startswith("cana"):
        return "outros"
    return "hf"


def _area_para_preco(grupo, areas):
    """Area (ha) que entra no preco: Cereais = area de Soja (sem Soja, a
    soma dos cereais); Outros e HF = soma das culturas do grupo."""
    if grupo == "cereais":
        soja = sum(a for c, a in areas if _sem_acento_min(c) == "soja")
        if soja > 0:
            return soja
    return sum(a for _c, a in areas)


def _area_preco_grupos(grupos, areas_grupo):
    """Varios tipos marcados: soma a area de preco de cada um (Cereais pela
    Soja, Outros e HF pela soma das culturas de cada um). `areas_grupo` =
    [(cultura, area, grupo)]."""
    return sum(_area_para_preco(g, [(c, a) for c, a, gg in areas_grupo if gg == g]) for g in grupos)


def rotulo_grupos(texto):
    """"cereais,outros" -> "Cereais, Outros"."""
    return ", ".join(GRUPOS_CULTURA.get(g, g) for g in (texto or "").split(",") if g)


app.jinja_env.filters["grupos_cultura"] = rotulo_grupos


def _area_preco_do_cliente(user_id):
    cad = models.get_cadastro_do_usuario(user_id) or {}
    return cad.get("area_preco_ha") or cad.get("area_ha")


def _plano_para_area(plano, area_ha, cot=None):
    """Plano com "preco pela area" (Premium, pedido do Alan, 08/11/2026):
    o valor total vem da tabela de apoio (area x U$/ha da faixa, em U$) e
    as parcelas seguem o ciclo. Sem area ou faixa sem U$/ha =
    `sob_consulta`. Outros planos voltam iguais."""
    if not plano or not plano.get("preco_por_area"):
        return plano
    p = dict(plano)
    preco = preco_pela_area(area_ha, cot) if area_ha else None
    p["area_preco_ha"] = area_ha
    if not preco or preco["total_usd"] is None:
        p.update(sob_consulta=True, valor=0.0, valor_parcela=0.0)
        return p
    total = round(preco["total_usd"], 2)
    p.update(sob_consulta=False, moeda=preco["moeda"], simbolo=preco["simbolo"], valor=total,
             valor_parcela=round(total / p["parcelas"], 2), faixa=preco["faixa"], usd_ha=preco["usd_ha"],
             preco_fixo=preco["preco_fixo"], area_cobrada=preco["area_cobrada"])
    return p


def _culturas_com_area(texto):
    """"Soja (1.200 ha), Milho" -> [("Soja", "1.200 ha"), ("Milho", None)]
    (cadastro antigo nao tem area por cultura)."""
    itens = []
    for parte in (texto or "").split(", "):
        parte = parte.strip()
        if not parte:
            continue
        m = re.fullmatch(r"(.+?) \(([\d.,]+ ha)\)", parte)
        itens.append((m.group(1), m.group(2)) if m else (parte, None))
    return itens


def _fmt_ha(area):
    """1500.0 -> "1.500"; 12.5 -> "12,5"."""
    texto = f"{area:,.2f}".rstrip("0").rstrip(".") if area % 1 else f"{area:,.0f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


MODALIDADES_CADASTRO = {"plano": "Assinar plano", "fazenda": "Ter acesso à fazenda cadastrada"}
PERFIS_CADASTRO = {"produtor": "Produtor", "tecnico": "Técnico do setor", "representante": "Quero representar a OneAgro"}
# Tecnico e quem quer representar nao criam conta: deixam o contato (pedido do Alan, 13/11/2026).
PERFIS_SO_CONTATO = ("tecnico", "representante")


def _sugerir_usuario(nome_completo):
    """'Nome Ultimo-sobrenome' (pedido do Alan); se ja' existir, acrescenta
    2, 3... ate' achar um livre."""
    partes = [p.capitalize() for p in nome_completo.split()]
    if not partes:
        return ""
    base = f"{partes[0]} {partes[-1]}" if len(partes) > 1 else partes[0]
    sugestao, n = base, 2
    while models.username_em_uso(sugestao):
        sugestao, n = f"{base} {n}", n + 1
    return sugestao


@app.route("/solicitar-acesso/usuario")
def verificar_usuario_cadastro():
    usuario = request.args.get("usuario", "").strip()
    return jsonify({
        "disponivel": len(usuario) >= 3 and not models.username_em_uso(usuario),
        "sugestao": _sugerir_usuario(request.args.get("nome") or usuario),
    })


@app.route("/solicitar-acesso/contato")
def verificar_contato_cadastro():
    """Confere ao digitar (pedido do Alan, 13/11/2026: erro avisado na hora, nao so' no fim do cadastro) se o
    celular e o e-mail sao validos e se ja' tem conta com eles."""
    telefone = re.sub(r"\D", "", request.args.get("codigo_pais", "55")) + re.sub(r"\D", "", request.args.get("numero", ""))
    email = request.args.get("email", "").strip()
    erros = {}
    if request.args.get("numero", "").strip():
        if not _is_valid_phone(telefone):
            erros["telefone"] = "Celular inválido -- informe DDD + número."
        elif models.conta_com_contato(telefone, "") == "telefone":
            erros["telefone"] = "Este celular já está cadastrado na OneAgro. Entre com a sua conta na tela de login."
    if email:
        if not _is_valid_email(email):
            erros["email"] = "E-mail inválido."
        elif models.conta_com_contato("", email) == "email":
            erros["email"] = "Este e-mail já está cadastrado na OneAgro. Entre com a sua conta na tela de login."
    return jsonify({"erros": erros})


@app.route("/solicitar-acesso/etapa1", methods=["POST"])
def salvar_etapa1_cadastro():
    """1a etapa do cadastro do produtor gravada ao clicar em "Avançar" (pedido do Alan, 13/11/2026): fica em
    Gerenciar Clientes e no Excel mesmo se a pessoa nao terminar."""
    form = request.form
    nome = " ".join(form.get("nome_completo", "").split())[:120]
    telefone = _telefone_from_form(form)
    email = form.get("email", "").strip()[:120]
    if not _is_valid_phone(telefone):
        telefone = ""
    if not _is_valid_email(email):
        email = ""
    if not nome or not (telefone or email):
        return jsonify({"ok": False})
    culturas = models.get_culturas_ativas()
    grupos = [g for g in GRUPOS_CULTURA if g in form.getlist("grupo_cultura")]
    partes = []
    for loc in _locais_do_form(form, culturas, grupos):
        onde = "/".join(x for x in (loc["cidade"], loc["uf"]) if x)
        areas = ", ".join(f"{c} {_fmt_ha(a)} ha" if a else c for c, a, _g in loc["areas_grupo"])
        partes.append(f"{loc['nome'] or 'Fazenda'}" + (f" ({onde})" if onde else "") + (f": {areas}" if areas else ""))
    pedido_id = models.salvar_pre_cadastro(nome, telefone, email, " ".join(form.get("grupo_economico", "").split())[:40],
                                           "; ".join(partes)[:1000])
    return jsonify({"ok": True, "id": pedido_id})


# Contato mostrado pro Tecnico do setor no cadastro (pedido do Alan, 08/11/2026).
CONTATO_COMERCIAL = {"nome": "Alan Mauro", "celular": "(43) 99114-7595", "whatsapp": "5543991147595",
                     "email": "contato@oneagro.com.br"}
app.jinja_env.globals.setdefault("contato_comercial", CONTATO_COMERCIAL)


def _area_txt(texto):
    try:
        return float((texto or "").strip().replace(".", "").replace(",", "."))
    except ValueError:
        return 0


def _locais_do_form(form, culturas, grupos):
    """Locais de plantio do cadastro: [{"nome", "lat", "lon", "com_mapa",
    "areas_grupo": [(cultura, area, grupo)]}]. Sem `local_idx` no form
    (formulario antigo), um local so' com os campos sem sufixo e sem mapa."""
    idxs = [i for i in form.getlist("local_idx") if i.isdigit()][:10]
    sufixos = [f"__{i}" for i in idxs] if idxs else [""]
    empresa = form.get("empresa", "").strip()
    locais = []
    for n, suf in enumerate(sufixos, 1):
        marcadas = [c for c in form.getlist(f"culturas{suf}") if c in culturas and _grupo_da_cultura(c) in grupos]
        areas_grupo = [(c, _area_txt(form.get(f"area_cultura{suf}__{c}" if suf else f"area_cultura__{c}")), _grupo_da_cultura(c))
                       for c in marcadas]
        outra = form.get(f"cultura_outra{suf}", "").strip() if "hf" in grupos else ""
        if outra:
            areas_grupo.append((outra, _area_txt(form.get(f"area_outra{suf}")), "hf"))
        lat, lon = _coordenada(form.get(f"local_lat{suf}")), _coordenada(form.get(f"local_lon{suf}"))
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            lat = lon = None
        nome = (form.get(f"local_nome{suf}") or "").strip()[:60] or (empresa if n == 1 and empresa else "")
        # Cidade/UF por fazenda (pedido do Alan, 08/11/2026); form antigo usa os do topo.
        cidade = (form.get(f"local_cidade{suf}") if suf else form.get("cidade", "")) or ""
        uf = (form.get(f"local_uf{suf}") if suf else form.get("uf", "")) or ""
        locais.append({"nome": nome, "cidade": cidade.strip()[:80], "uf": uf, "lat": lat, "lon": lon,
                       "com_mapa": bool(idxs), "areas_grupo": areas_grupo})
    return locais


def _somar_por_cultura(areas_grupo):
    """[(cultura, area somada de todos os locais)] na ordem em que apareceram."""
    total = {}
    for c, a, _g in areas_grupo:
        total[c] = total.get(c, 0) + a
    return list(total.items())


MAX_EXTRAS_RELATORIO = 2


def _extras_do_form(form, n_locais):
    """Ate' 2 pessoas que tambem recebem o relatorio (pedido do Alan,
    08/11/2026): [{"nome", "telefone", "locais": [indices]}], erro."""
    extras = []
    for k in range(1, MAX_EXTRAS_RELATORIO + 1):
        nome = " ".join((form.get(f"extra_nome__{k}") or "").split())[:60]
        numero = re.sub(r"\D", "", form.get(f"numero_telefone__extra{k}", ""))
        if not nome and not numero:
            continue
        telefone = re.sub(r"\D", "", form.get(f"codigo_pais__extra{k}", "55")) + numero
        if not nome or not _is_valid_phone(telefone):
            return [], f"Contato {k} que recebe o relatório: informe o nome e um celular válido (DDD + número)."
        locais = [int(i) for i in form.getlist(f"extra_locais__{k}") if i.isdigit() and int(i) < n_locais]
        if not locais:
            locais = list(range(n_locais))
        extras.append({"nome": nome, "telefone": telefone, "locais": locais})
    return extras, None


def _criar_locais_e_extras(user_id, username, locais, extras, plano):
    """Cada local com coordenada vira area monitorada + fazenda estimada (com
    as culturas/area dele); cada pessoa extra vira subordinado do cliente,
    recebendo o relatorio so' das fazendas dos locais marcados."""
    plano = plano or models.plano_free()
    sites = []
    for loc in locais:
        site = None
        if loc["lat"] is not None:
            ponto_id = models.criar_cliente_ponto(user_id, loc["nome"], loc["lat"], loc["lon"], "")
            models.set_culturas_do_ponto(
                ponto_id, ", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a, _g in loc["areas_grupo"]),
                sum(a for _c, a, _g in loc["areas_grupo"]), loc["cidade"], loc["uf"])
            site = _criar_fazenda_estimada_da_lavoura(user_id, ponto_id, loc["nome"], loc["lat"], loc["lon"], plano,
                                                      username=username)
            _preencher_safras(site, [(c, a) for c, a, _g in loc["areas_grupo"]])
        sites.append(site)
    ids = models.site_ids_por_nome(sites)
    for ex in extras:
        sub_id = models.create_subordinado(user_id, ex["nome"], ex["telefone"], pelo_cliente=True)
        models.set_subordinado_report_sites(sub_id, [ids[sites[i]] for i in ex["locais"] if sites[i] in ids])


def _contexto_cadastro(culturas):
    """Culturas por grupo e planos (com o que a tela precisa pra calcular o
    preco pela area enquanto a pessoa digita)."""
    cot = cotacao.dolar()
    return {
        "culturas": culturas, "grupos": GRUPOS_CULTURA,
        "grupo_de": {c: _grupo_da_cultura(c) for c in culturas},
        "planos": models.get_planos(apenas_ativos=True), "recursos": models.RECURSOS_PLANO_CLIENTE,
        "faixas_preco": [{"ate": f["ate_ha"], "usd_ha": f["usd_ha"], "fixo": f["fixo"]} for f in _tabela_precificacao()],
        "moeda_tabela": _moeda_tabela(),
        "cotacao_valor": cot["valor"] if cot else None, "contato_comercial": CONTATO_COMERCIAL, "max_extras": MAX_EXTRAS_RELATORIO,
        # Cadastro com a conta Google (pedido do Alan, 26/11/2026): nome e e-mail vem do Google e nao pede senha.
        "google_cad": session.get("google_cadastro"), "google_login": google_drive.configurado(),
    }


@app.route("/solicitar-acesso", methods=["GET", "POST"])
def solicitar_acesso():
    """Cadastro publico (pedido do Alan, 31/10/2026): a conta nasce na hora
    e a pessoa ja' entra. "Assinar plano" vira cliente do app (escolhe o
    plano e informa CPF/CNPJ na tela da assinatura); "Ter acesso a fazenda
    cadastrada" vira Usuario sem nenhuma fazenda ate' o Master liberar. O
    Master ve cada cadastro em Configuracoes > Novos cadastros."""
    if current_user.is_authenticated:
        return redirect(url_for("index"))
    culturas = models.get_culturas_ativas()
    form = request.form
    if request.method == "POST":
        modalidade = "fazenda" if form.get("modalidade") == "fazenda" else "plano"
        # Um perfil so' (pedido do Alan, 08/11/2026): Produtor OU Tecnico do setor.
        perfis = [p for p in form.getlist("perfil") if p in PERFIS_CADASTRO][:1]
        nome_completo = " ".join(form.get("nome_completo", "").split())
        email = form.get("email", "").strip()
        telefone = _telefone_from_form(form)
        if perfis and perfis[0] in PERFIS_SO_CONTATO:
            return _pedido_de_contato(perfis[0], nome_completo, telefone, email, culturas)
        # Usuario fica na 2a etapa ja' sugerido; vazio = sugestao pelo nome (pedido do Alan, 13/11/2026).
        username = " ".join(form.get("username", "").split()) or (
            _sugerir_usuario(nome_completo) if len(nome_completo.split()) >= 2 else "")
        uf = form.get("uf", "")
        # Mais de um tipo de cultura ao mesmo tempo (pedido do Alan, 08/11/2026).
        grupos = [g for g in GRUPOS_CULTURA if g in form.getlist("grupo_cultura")]
        planos_venda = models.get_planos(apenas_ativos=True)
        # Tecnico do setor nao escolhe plano: fala com a OneAgro (pedido do Alan, 08/11/2026).
        plano_escolhido = None if "tecnico" in perfis else next(
            (p for p in planos_venda if str(p["id"]) == form.get("plano_id")), None)

        # Locais de plantio (pedido do Alan, 08/11/2026): cada um com nome,
        # coordenadas e as culturas/areas dele; o total do cadastro soma todos.
        locais = _locais_do_form(form, culturas, grupos)
        areas_grupo = [x for loc in locais for x in loc["areas_grupo"]]
        areas = _somar_por_cultura(areas_grupo)
        area_ha = sum(a for _c, a in areas)
        extras, erro_extras = _extras_do_form(form, len(locais))
        senha = form.get("senha", "")
        google_cad = session.get("google_cadastro")
        com_google = bool(google_cad) and email.lower() == google_cad["email"].lower()
        if com_google:
            senha = secrets.token_urlsafe(18)  # entra com o Google; senha aleatoria (pode trocar depois)
        erro = None
        if not perfis:
            erro = "Marque se você é produtor ou técnico do setor."
        elif len(nome_completo.split()) < 2:
            erro = "Informe o seu nome completo (nome e sobrenome)."
        elif len(username) < 3:
            erro = "O usuário precisa ter pelo menos 3 letras."
        elif models.username_em_uso(username):
            erro = f"O usuário \"{username}\" já existe. Sugestão: {_sugerir_usuario(nome_completo)}."
        elif not _is_valid_phone(telefone):
            erro = "Celular inválido -- informe DDD + número."
        elif not email or not _is_valid_email(email):
            erro = "Informe um e-mail válido."
        elif (ja_cadastrado := models.conta_com_contato(telefone, email)):
            # Mesma pessoa tentando um 2o cadastro (pedido do Alan, 01/11/2026)
            erro = (f"Este {'celular' if ja_cadastrado == 'telefone' else 'e-mail'} já está cadastrado na OneAgro. "
                    "Entre com a sua conta na tela de login (se não lembrar o usuário ou a senha, fale com a OneAgro).")
        elif any(not loc["nome"] for loc in locais):
            erro = "Informe o nome de cada fazenda."
        elif (sem_cidade := [loc["nome"] for loc in locais if not loc["cidade"] or loc["uf"] not in UFS_BR]):
            erro = f"Informe a cidade e o estado de: {', '.join(sem_cidade)}."
        elif not grupos:
            erro = "Escolha o tipo de cultura: Cereais, HF e/ou Outros."
        elif (sem_cultura := [loc["nome"] for loc in locais if not loc["areas_grupo"]]):
            erro = f"Marque pelo menos uma cultura em: {', '.join(sem_cultura)}."
        elif (sem_area := [f"{c} ({loc['nome']})" if len(locais) > 1 else c
                           for loc in locais for c, a, _g in loc["areas_grupo"] if a <= 0]):
            erro = f"Informe a área (hectares) de: {', '.join(sem_area)}."
        elif (sem_local := [loc["nome"] for loc in locais if loc["com_mapa"] and loc["lat"] is None]):
            erro = f"Marque no mapa (ou digite as coordenadas) de: {', '.join(sem_local)}."
        elif erro_extras:
            erro = erro_extras
        elif not com_google and len(senha) < 6:
            erro = "A senha precisa ter pelo menos 6 caracteres."
        elif not com_google and senha != form.get("senha_confirmar", ""):
            erro = "A confirmação não bate com a senha."
        elif not form.get("aceite"):
            erro = "É preciso aceitar os termos de uso para continuar."
        if erro:
            flash(erro, "error")
            etapa_erro = 2 if erro in (erro_extras,) or any(t in erro for t in ("usuário", "senha", "confirmação", "termos")) else 1
            return render_template("solicitar_acesso.html", **_contexto_cadastro(culturas), ufs=UFS_BR,
                                   modalidades=MODALIDADES_CADASTRO, perfis=PERFIS_CADASTRO, form=form, etapa_erro=etapa_erro)
        else:
            try:
                if modalidade == "plano":
                    user_id = models.criar_cliente(username, senha, email, telefone, "", None)
                else:
                    models.create_user(username, senha, email=email, telefone=telefone)
                    user_id = models.get_user_by_username(username)["id"]
            except sqlite3.IntegrityError:
                flash(f"O usuário \"{username}\" acabou de ser usado. Sugestão: {_sugerir_usuario(nome_completo)}.", "error")
                return render_template("solicitar_acesso.html", **_contexto_cadastro(culturas), ufs=UFS_BR, modalidades=MODALIDADES_CADASTRO,
                                       perfis=PERFIS_CADASTRO, form=form)
            registro = {
                "username": username, "nome_completo": nome_completo, "perfil": ",".join(perfis), "email": email,
                "telefone": telefone, "tipo": "cliente" if modalidade == "plano" else "usuario",
                # a fazenda/cidade/UF da conta = as da 1a fazenda informada
                "empresa": locais[0]["nome"], "cidade": locais[0]["cidade"], "uf": locais[0]["uf"],
                "culturas": ", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a in areas), "area_ha": area_ha,
                "grupo_cultura": ",".join(grupos),
                "area_preco_ha": sum(_area_preco_grupos(grupos, loc["areas_grupo"]) for loc in locais),
                "mensagem": form.get("mensagem", "").strip(), "user_id": user_id,
                "grupo_economico": " ".join(form.get("grupo_economico", "").split())[:40],
            }
            models.registrar_cadastro(registro)
            models.concluir_pre_cadastro(telefone, email)
            session.pop("google_cadastro", None)
            if modalidade == "plano":
                _criar_locais_e_extras(user_id, username, locais, extras, plano_escolhido)
            login_user(User(models.get_user_by_id(user_id)), remember=True)
            if modalidade == "plano" and "tecnico" in perfis:
                c = CONTATO_COMERCIAL
                flash(f"Conta criada! Para o plano, entre em contato com {c['nome']} -- cel. {c['celular']}, "
                      f"e-mail {c['email']}.", "success")
                return redirect(url_for("cliente_assinatura"))
            if modalidade == "plano":
                if plano_escolhido and not plano_escolhido["preco_por_area"] and plano_escolhido["valor"] <= 0:
                    # Plano gratis escolhido no cadastro: ja' libera (mesmo caminho de cliente_assinar).
                    models.atualizar_assinatura(user_id, plano_id=plano_escolhido["id"], status="ativa",
                                                cortesia_ate=models.fim_free(models.get_assinatura(user_id)))
                    flash(f"Conta criada e plano {plano_escolhido['nome']} ativado!", "success")
                    return redirect(url_for("cliente_home"))
                if plano_escolhido:
                    flash("Conta criada! Confirme o plano e informe o CPF/CNPJ para a cobrança.", "success")
                    return redirect(url_for("cliente_assinatura", plano=plano_escolhido["id"]))
                flash("Conta criada! Agora escolha o seu plano para liberar o acesso.", "success")
                return redirect(url_for("cliente_assinatura"))
            flash("Conta criada! A OneAgro vai liberar as fazendas para você -- assim que isso acontecer, elas aparecem aqui.", "success")
            return redirect(url_for("index"))
    if not form and session.get("google_cadastro"):
        g_cad = session["google_cadastro"]
        from werkzeug.datastructures import MultiDict
        form = MultiDict({"nome_completo": g_cad.get("nome", ""), "email": g_cad["email"]})
        if g_cad.get("perfil") in PERFIS_CADASTRO:
            form["perfil"] = g_cad["perfil"]
    return render_template("solicitar_acesso.html", **_contexto_cadastro(culturas), ufs=UFS_BR, modalidades=MODALIDADES_CADASTRO,
                           perfis=PERFIS_CADASTRO, form=form)


def _pedido_de_contato(perfil, nome_completo, telefone, email, culturas):
    """Tecnico do setor / Quero representar a OneAgro (pedido do Alan, 13/11/2026): sem conta; guarda o
    pedido e mostra o contato comercial da OneAgro (aviso no WhatsApp saiu, 26/11/2026)."""
    form = request.form
    empresa = " ".join(form.get("empresa", "").split())[:80]
    erro = None
    if len(nome_completo.split()) < 2:
        erro = "Informe o seu nome completo (nome e sobrenome)."
    elif not empresa:
        erro = "Informe a empresa."
    elif not _is_valid_phone(telefone):
        erro = "Celular inválido -- informe DDD + número."
    elif not email or not _is_valid_email(email):
        erro = "Informe um e-mail válido."
    if erro:
        flash(erro, "error")
        return render_template("solicitar_acesso.html", **_contexto_cadastro(culturas), ufs=UFS_BR,
                               modalidades=MODALIDADES_CADASTRO, perfis=PERFIS_CADASTRO, form=form)
    models.registrar_pedido_contato(perfil, nome_completo, empresa, telefone, email)
    session.pop("google_cadastro", None)
    return render_template("solicitar_acesso.html", **_contexto_cadastro(culturas), ufs=UFS_BR,
                           modalidades=MODALIDADES_CADASTRO, perfis=PERFIS_CADASTRO, form={},
                           contato_enviado={"nome": nome_completo.split()[0], "perfil": perfil})


def _cobrar_ou_avisar(user_id, plano, credito=0):
    if not asaas.configurado():
        flash("Conta criada! O pagamento online ainda não está disponível -- a OneAgro vai entrar em contato para liberar seu acesso.", "success")
        return redirect(url_for("cliente_assinatura"))
    try:
        link = _iniciar_cobranca(user_id, plano, credito)
    except asaas.AsaasErro as e:
        print(f"[assinatura] falha ao criar cobranca do cliente {user_id}: {e}")
        flash(f"Não foi possível gerar a cobrança agora ({e}). Tente de novo em alguns minutos.", "error")
        return redirect(url_for("cliente_assinatura"))
    if link:
        return redirect(link)
    flash("Assinatura criada. A fatura chega no seu e-mail.", "success")
    return redirect(url_for("cliente_assinatura"))


@app.route("/app/assinatura")
@login_required
def cliente_assinatura():
    if not current_user.is_cliente:
        abort(403)
    assinatura, plano, liberada = _cliente_contexto()
    area = _area_preco_do_cliente(int(current_user.id))
    cot = cotacao.dolar()
    planos = [_plano_para_area(p, area, cot) for p in models.get_planos()]
    # Vindo do cadastro com o plano escolhido: so' esse plano (pedido do Alan, 08/11/2026).
    plano_sel = request.args.get("plano", "")
    escolhido = [p for p in planos if str(p["id"]) == plano_sel and p["ativo"] and not p.get("sob_consulta")]
    cad = models.get_cadastro_do_usuario(int(current_user.id)) or {}
    # Com plano ja' escolhido, a lista some; "Fazer upgrade de plano" mostra so' os
    # planos acima do atual (Ordem maior em Planos e Valores) -- pedido do Alan, 08/11/2026.
    superiores = _planos_superiores(plano, planos)
    upgrade = request.args.get("upgrade") == "1" and bool(superiores)
    tem_plano = bool(plano) and (assinatura or {}).get("status") != "cancelada"
    credito = 0
    if upgrade:
        lista = superiores
        # Desconto do que ja' foi pago no plano atual (pedido do Alan, 08/11/2026).
        credito = models.credito_para_upgrade(int(current_user.id), (assinatura or {}).get("asaas_subscription_id"))
        for p in lista:
            total = _total_em_reais(p, cot)
            if credito and total:
                restante = max(total - credito, 0)
                p["com_desconto"] = {"total": restante, "parcela": round(restante / p["parcelas"], 2)}
    else:
        lista = escolhido or planos
    return render_template(
        "cliente_assinatura.html", assinatura=assinatura, plano=plano, liberada=liberada,
        acesso_ate=models.acesso_ate(assinatura), pagamentos=models.get_pagamentos(int(current_user.id)),
        # Todos os planos aparecem; os fora de venda (ou ainda sem preco, como
        # os pagos recem-criados) ficam visiveis como "Em breve", sem escolha.
        # Plano com preco pela area ja' vem com o preco da area do cliente.
        planos=lista, so_plano_escolhido=bool(escolhido) and not upgrade,
        pode_assinar=_pode_assinar(assinatura) or upgrade,
        mostrar_planos=upgrade or bool(escolhido) or not tem_plano, upgrade=upgrade, superiores=superiores,
        credito=credito,
        plano_sel=plano_sel,
        # Sem nenhuma lavoura ainda: marca no mapa onde sera' a area monitorada.
        pedir_local=not models.get_cliente_pontos(int(current_user.id)), nome_area=cad.get("empresa") or "",
        area_total=(models.get_cadastro_do_usuario(int(current_user.id)) or {}).get("area_ha"),
        recursos=models.RECURSOS_PLANO_CLIENTE, sem_prazo=models.SEM_PRAZO, free_ate=_acesso_cliente()[2],
        dias_free=models.DIAS_FREE, formas_pagamento=asaas.FORMAS_PAGAMENTO,
        fazendas_adicionais=_fazendas_adicionais(int(current_user.id)),
    )


def _fazendas_adicionais(user_id):
    """Fazendas com cobranca propria (area a mais), com situacao, valor e a
    fatura em aberto."""
    pagamentos = models.get_pagamentos(user_id)
    lista = []
    for p in models.get_cliente_pontos(user_id):
        situacao = _situacao_adicional(p)
        if not situacao:
            continue
        p["situacao"] = situacao
        p["fatura"] = next((pg["invoice_url"] for pg in pagamentos if pg.get("ponto_id") == p["id"]
                            and pg.get("status") not in models.PAGAMENTO_CONFIRMADO + ("DELETED", "REFUNDED")
                            and pg.get("invoice_url")), None)
        lista.append(p)
    return lista


def _total_em_reais(plano, cot=None):
    """Total do plano em R$ (U$ pela cotacao do dia); None sem cotacao."""
    if plano.get("moeda") != "USD":
        return float(plano["valor"])
    cot = cot or cotacao.dolar()
    return round(plano["valor"] * cot["valor"], 2) if cot else None


def _planos_superiores(plano, planos):
    """Planos a venda acima do atual (Ordem maior); sem plano atual, nenhum."""
    if not plano:
        return []
    return [p for p in planos if p["ativo"] and not p.get("sob_consulta") and p["id"] != plano["id"]
            and p["ordem"] > plano["ordem"]]


def _coordenada(texto):
    """"-15,601" / "-15.601" -> -15.601; vazio ou invalido -> None."""
    try:
        return float((texto or "").strip().replace(",", "."))
    except ValueError:
        return None


def _pode_assinar(assinatura):
    return not assinatura or not assinatura.get("asaas_subscription_id") or assinatura.get("status") == "cancelada"


@app.route("/app/assinatura/assinar", methods=["POST"])
@login_required
def cliente_assinar():
    if not current_user.is_cliente or _no_app_loja():
        abort(403)
    assinatura = models.get_assinatura(int(current_user.id))
    plano = next((p for p in models.get_planos(apenas_ativos=True) if str(p["id"]) == request.form.get("plano_id")), None)
    atual = models.get_plano(assinatura["plano_id"]) if assinatura and assinatura.get("plano_id") else None
    eh_upgrade = bool(request.form.get("upgrade")) and plano and atual and plano["ordem"] > atual["ordem"]
    credito = 0
    if eh_upgrade:
        credito = models.credito_para_upgrade(int(current_user.id), assinatura.get("asaas_subscription_id"))
        models.fechar_pagamentos_sem_assinatura(int(current_user.id), assinatura.get("asaas_subscription_id"))
    if eh_upgrade and assinatura.get("asaas_subscription_id") and assinatura.get("status") != "cancelada":
        # Upgrade: a assinatura antiga no Asaas e' cancelada e a nova toma o lugar.
        try:
            asaas.cancelar_assinatura(assinatura["asaas_subscription_id"])
        except asaas.AsaasErro as e:
            flash(f"Não foi possível trocar de plano agora ({e}). Tente de novo em alguns minutos.", "error")
            return redirect(url_for("cliente_assinatura", upgrade=1))
        models.atualizar_assinatura(int(current_user.id), asaas_subscription_id=None, status="pendente")
        assinatura = models.get_assinatura(int(current_user.id))
    if not _pode_assinar(assinatura):
        flash("Você já tem uma assinatura em andamento.", "error")
        return redirect(url_for("cliente_assinatura"))
    if not plano:
        flash("Escolha um plano.", "error")
        return redirect(url_for("cliente_assinatura"))
    plano = _plano_para_area(plano, _area_preco_do_cliente(int(current_user.id)))
    if plano.get("sob_consulta"):
        flash(f"O preço do plano {plano['nome']} depende da sua área plantada -- a OneAgro vai entrar em contato.", "error")
        return redirect(url_for("cliente_assinatura"))
    if request.form.get("pedir_local") and not models.get_cliente_pontos(int(current_user.id)):
        # Area monitorada marcada no mapa da assinatura (pedido do Alan, 08/11/2026) vira a 1a lavoura.
        lat, lon = _coordenada(request.form.get("lat")), _coordenada(request.form.get("lon"))
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            flash("Marque no mapa (ou digite as coordenadas) onde será a fazenda monitorada.", "error")
            return redirect(url_for("cliente_assinatura", plano=plano["id"]))
        nome = (request.form.get("nome_area") or "").strip()[:60] or "Fazenda monitorada"
        ponto_id = models.criar_cliente_ponto(int(current_user.id), nome, lat, lon, "")
        site = _criar_fazenda_estimada_da_lavoura(int(current_user.id), ponto_id, nome, lat, lon, plano)
        _preencher_safras(site, _pares_cultura_area({}, models.get_cadastro_do_usuario(int(current_user.id))))
    if plano["valor"] <= 0:
        # Plano gratis: libera na hora, sem cobranca nem CPF/CNPJ.
        # Free vale 7 dias a partir do cadastro (pedido do Alan, 08/11/2026).
        fim = models.fim_free(assinatura)
        if fim < _hoje_cuiaba().isoformat():
            flash(f"O plano {plano['nome']} vale {models.DIAS_FREE} dias a partir do cadastro e já terminou -- escolha um plano pago.", "error")
            return redirect(url_for("cliente_assinatura"))
        models.atualizar_assinatura(int(current_user.id), plano_id=plano["id"], status="ativa", cortesia_ate=fim)
        flash(f"Plano {plano['nome']} ativado!", "success")
        return redirect(url_for("cliente_home"))
    cpf_cnpj = _CPF_CNPJ_RE.sub("", request.form.get("cpf_cnpj", "")) or (assinatura or {}).get("cpf_cnpj") or ""
    if not _cpf_cnpj_valido(cpf_cnpj):
        flash("Informe um CPF ou CNPJ válido para a cobrança.", "error")
        return redirect(url_for("cliente_assinatura"))
    plano_atual = models.get_plano(assinatura["plano_id"]) if assinatura and assinatura.get("plano_id") else None
    if (assinatura or {}).get("cortesia_ate") == models.SEM_PRAZO or (
            plano_atual and plano_atual["valor"] <= 0 and not plano_atual.get("preco_por_area")):
        # Saindo do gratis pra um pago: o acesso do plano pago depende do
        # pagamento (ate' la', o Free dos 7 dias -- `_acesso_cliente`).
        models.atualizar_assinatura(int(current_user.id), cortesia_ate=None, status="pendente")
    models.atualizar_assinatura(int(current_user.id), plano_id=plano["id"], cpf_cnpj=cpf_cnpj)
    if credito > 0 and credito >= (_total_em_reais(plano) or float("inf")):
        # O que ja' foi pago cobre o plano novo inteiro: troca sem cobranca nova.
        models.atualizar_assinatura(int(current_user.id), status="ativa")
        flash(f"Plano {plano['nome']} ativado -- o valor já pago cobre o plano novo.", "success")
        return redirect(url_for("cliente_assinatura"))
    if credito > 0:
        flash(f"Desconto de {_dinheiro(credito)} do plano anterior aplicado nas parcelas.", "success")
    return _cobrar_ou_avisar(int(current_user.id), plano, credito)


@app.route("/app/assinatura/cancelar", methods=["POST"])
@login_required
def cliente_cancelar_assinatura():
    if not current_user.is_cliente:
        abort(403)
    user_id = int(current_user.id)
    assinatura = models.get_assinatura(user_id)
    if assinatura and assinatura.get("asaas_subscription_id") and assinatura["status"] != "cancelada":
        try:
            asaas.cancelar_assinatura(assinatura["asaas_subscription_id"])
        except asaas.AsaasErro as e:
            flash(f"Não foi possível cancelar agora ({e}). Tente de novo em alguns minutos.", "error")
            return redirect(url_for("cliente_assinatura"))
    models.atualizar_assinatura(user_id, status="cancelada")
    flash("Assinatura cancelada. Seu acesso continua até o fim do período já pago.", "success")
    return redirect(url_for("cliente_assinatura"))


@app.route("/app/assinatura/forma-pagamento", methods=["POST"])
@login_required
def cliente_forma_pagamento():
    """PIX ou cartao de credito (pedido do Alan, 08/11/2026): vale pras
    proximas cobrancas e as faturas em aberto, do plano e das fazendas
    adicionais."""
    if not current_user.is_cliente or _no_app_loja():
        abort(403)
    forma = request.form.get("forma_pagamento", "")
    if forma not in asaas.FORMAS_PAGAMENTO:
        return _save_response("Escolha PIX ou cartão de crédito.", "cliente_assinatura", ok=False)
    user_id = int(current_user.id)
    assinatura = models.get_assinatura(user_id) or {}
    subs = [assinatura.get("asaas_subscription_id")] if assinatura.get("status") != "cancelada" else []
    subs += [p["adicional_subscription_id"] for p in models.get_cliente_pontos(user_id)
             if p.get("adicional_subscription_id") and p.get("adicional_status") != "cancelada"]
    if asaas.configurado():
        for sub in filter(None, subs):
            try:
                asaas.alterar_forma_pagamento(sub, forma)
            except asaas.AsaasErro as e:
                return _save_response(f"Não foi possível trocar a forma de pagamento agora ({e}). Tente de novo em alguns minutos.",
                                      "cliente_assinatura", ok=False)
    models.atualizar_assinatura(user_id, forma_pagamento=forma)
    return _save_response(f"Forma de pagamento: {asaas.FORMAS_PAGAMENTO[forma]}.", "cliente_assinatura")


@app.route("/app/assinatura/fazenda/<int:ponto_id>/cobrar", methods=["POST"])
@login_required
def cliente_cobrar_fazenda(ponto_id):
    """Gera de novo a cobranca da fazenda adicional que falhou na hora."""
    if not current_user.is_cliente or _no_app_loja():
        abort(403)
    ponto = models.get_cliente_ponto(int(current_user.id), ponto_id)
    if not ponto or ponto.get("adicional_status") != "pendente" or ponto.get("adicional_subscription_id"):
        abort(404)
    erro = _gerar_cobranca_adicional(int(current_user.id), ponto_id)
    flash(f"Não foi possível gerar a cobrança agora ({erro})." if erro else "Cobrança gerada.", "error" if erro else "success")
    return redirect(url_for("cliente_assinatura"))


@app.route("/app/conta", methods=["GET", "POST"])
@login_required
def cliente_conta():
    """Troca de senha. A tela "Conta" e' a cliente_home (Culturas + Conta
    juntas, pedido do Alan, 08/11/2026)."""
    if not current_user.is_cliente:
        abort(403)
    if request.method == "POST":
        user_id = int(current_user.id)
        row = models.get_user_by_id(user_id)
        atual = request.form.get("senha_atual", "")
        nova = request.form.get("senha_nova", "")
        if not check_password_hash(row["password_hash"], atual):
            erro = "Senha atual incorreta."
        elif len(nova) < 6:
            erro = "A nova senha precisa ter pelo menos 6 caracteres."
        elif nova != request.form.get("senha_confirmar", ""):
            erro = "A confirmação não bate com a nova senha."
        else:
            erro = None
            models.set_user_password(user_id, nova)
        if request.headers.get("X-Autosave") == "1":
            return {"ok": not erro, "message": erro or "Senha alterada."}
        flash(erro or "Senha alterada.", "error" if erro else "success")
    return redirect(url_for("cliente_home"))


@app.route("/app/conta/editar", methods=["GET", "POST"])
@login_required
def cliente_conta_editar():
    """Corrigir os dados digitados no cadastro: nome, grupo economico,
    e-mail e celular (pedido do Alan, 08/11/2026). Trocar o grupo renomeia
    as fazendas ("<grupo> - <fazenda>")."""
    if not current_user.is_cliente:
        abort(403)
    user_id = int(current_user.id)
    user = models.get_user_by_id(user_id)
    cad = models.get_cadastro_do_usuario(user_id) or {}
    form = request.form
    if request.method == "POST":
        nome_completo = " ".join(form.get("nome_completo", "").split())[:80]
        grupo = " ".join(form.get("grupo_economico", "").split())[:40]
        email = form.get("email", "").strip()
        telefone = re.sub(r"\D", "", form.get("codigo_pais", "55")) + re.sub(r"\D", "", form.get("numero_telefone", ""))
        erro = None
        if len(nome_completo.split()) < 2:
            erro = "Informe o seu nome completo (nome e sobrenome)."
        elif not _is_valid_phone(telefone):
            erro = "Celular inválido -- informe DDD + número."
        elif email and not _is_valid_email(email):
            erro = "E-mail inválido."
        elif (ja := models.conta_com_contato(telefone, email, exceto_user_id=user_id)):
            erro = ("Esse celular" if ja == "telefone" else "Esse e-mail") + " já está em outra conta."
        autosave = request.headers.get("X-Autosave") == "1"
        if erro:
            if autosave:
                return jsonify(ok=False, erro=erro)
            flash(erro, "error")
        else:
            models.set_user_contato(user_id, email, telefone)
            models.atualizar_dados_cadastro(user_id, nome_completo=nome_completo, grupo_economico=grupo,
                                            email=email, telefone=telefone)
            if grupo != (cad.get("grupo_economico") or ""):
                for p in models.get_cliente_pontos(user_id):
                    _renomear_fazenda_cliente(user_id, p, user["username"])
            if autosave:
                return jsonify(ok=True)
            flash("Dados atualizados.", "success")
            return redirect(url_for("cliente_home"))
    tel = (form.get("codigo_pais", "") + form.get("numero_telefone", "")) if form else (user["telefone"] or "")
    return render_template("cliente_conta_editar.html", user=user, cadastro=cad, form=form,
                           codigo_pais=(form.get("codigo_pais") if form else tel[:2]) or "55",
                           numero=(form.get("numero_telefone") if form else tel[2:]) or "")


@app.route("/app/conta/conferir-senha", methods=["POST"])
@login_required
def cliente_conferir_senha():
    """Confere a senha atual enquanto o cliente digita (aba Conta)."""
    if not current_user.is_cliente:
        abort(403)
    row = models.get_user_by_id(int(current_user.id))
    return jsonify(ok=check_password_hash(row["password_hash"], request.form.get("senha", "")))


def _excluir_cliente(user_id):
    assinatura = models.get_assinatura(user_id)
    if assinatura and assinatura.get("asaas_subscription_id") and assinatura["status"] != "cancelada":
        try:
            asaas.cancelar_assinatura(assinatura["asaas_subscription_id"])
        except asaas.AsaasErro as e:
            return str(e)
    models.delete_user(user_id)
    return None


@app.route("/app")
@login_required
def cliente_home():
    """Aba Conta -- abre mesmo sem acesso liberado (prazo vencido sem
    pagamento so' tem Conta e Assinatura; pedido do Alan, 08/11/2026)."""
    if not current_user.is_cliente:
        abort(403)
    plano, liberada, _free_ate = _acesso_cliente()
    plano = plano if liberada else None
    pontos = models.get_cliente_pontos(int(current_user.id))
    for p in pontos:
        p["liberado"] = bool(plano) and models.ponto_liberado(p)
        p["situacao_adicional"] = _situacao_adicional(p)
    cad = models.get_cadastro_do_usuario(int(current_user.id)) or {}
    return render_template(
        "cliente_home.html", pontos=pontos, plano=plano,
        # Culturas do cadastro (pedido do Alan, 08/11/2026: "Lavouras" virou "Culturas").
        cadastro=cad, culturas_lista=_culturas_com_area(cad.get("culturas")),
        user=models.get_user_by_id(int(current_user.id)),
        extras=_extras_do_cliente(int(current_user.id), pontos, so_do_cliente=True), max_extras=MAX_EXTRAS_RELATORIO,
        voltar=_caminho_interno(request.referrer) or "",
        resumos={p["id"]: _resumo_ponto_cliente(p, plano) for p in pontos if p["liberado"]},
        urls_offline=[url_for("cliente_ponto", ponto_id=p["id"]) for p in pontos] + [url_for("cliente_regiao")],
    )


def _caminho_interno(url):
    """Caminho (com query) se `url` e' deste site e nao e' a propria Culturas;
    senao None -- evita redirecionar pra fora do site."""
    from urllib.parse import urlsplit
    if not url:
        return None
    partes = urlsplit(url)
    if partes.netloc and partes.netloc != request.host:
        return None
    if not partes.path.startswith("/") or partes.path.startswith("//") or partes.path.rstrip("/") == "/app":
        return None
    return partes.path + (f"?{partes.query}" if partes.query else "")


@app.route("/app/destinatarios", methods=["POST"])
@login_required
def cliente_destinatarios():
    """Cliente troca as (ate' 2) pessoas que tambem recebem o relatorio e
    de quais areas (pedido do Alan, 08/11/2026). Substitui as anteriores.
    A aba Conta salva sozinha (`X-Autosave`, responde JSON)."""
    if not current_user.is_cliente:
        abort(403)
    autosave = request.headers.get("X-Autosave") == "1"
    user_id = int(current_user.id)
    pontos = models.get_cliente_pontos(user_id)
    por_id = {str(p["id"]): p for p in pontos}
    form = request.form
    novos = []
    for k in range(1, MAX_EXTRAS_RELATORIO + 1):
        nome = " ".join((form.get(f"extra_nome__{k}") or "").split())[:60]
        numero = re.sub(r"\D", "", form.get(f"numero_telefone__extra{k}", ""))
        if not nome and not numero:
            continue
        telefone = re.sub(r"\D", "", form.get(f"codigo_pais__extra{k}", "55")) + numero
        if not nome or not _is_valid_phone(telefone):
            erro = f"Contato {k}: informe o nome e um celular válido (DDD + número)."
            if autosave:
                return jsonify(ok=False, erro=erro)
            flash(erro, "error")
            return redirect(url_for("cliente_home"))
        sites = [por_id[i]["site_name"] for i in form.getlist(f"extra_pontos__{k}") if i in por_id and por_id[i].get("site_name")]
        novos.append((nome, telefone, sites))
    # So' os indicados pelo proprio cliente; os incluidos pela equipe na aba
    # Usuarios ficam (pedido do Alan, 10/11/2026).
    for sub in models.get_owner_subordinados(user_id):
        if sub["pelo_cliente"]:
            models.delete_subordinado(sub["id"])
    for nome, telefone, sites in novos:
        sub_id = models.create_subordinado(user_id, nome, telefone, pelo_cliente=True)
        models.set_subordinado_report_sites(sub_id, list(models.site_ids_por_nome(sites).values()))
    if autosave:
        return jsonify(ok=True)
    flash("Pronto! Quem recebe o relatório foi atualizado.", "success")
    # Volta pra tela de onde o cliente veio (pedido do Alan, 08/11/2026).
    return redirect(_caminho_interno(form.get("voltar")) or url_for("cliente_home"))


@app.route("/app/pontos/novo", methods=["GET", "POST"])
@cliente_required
def cliente_ponto_novo():
    """Nova fazenda do cliente com as mesmas opcoes do cadastro (tipo de
    cultura, culturas e area de cada uma; pedido do Alan, 08/11/2026). A area
    a mais gera cobranca adicional (`_cobrar_fazenda_adicional`)."""
    user_id = int(current_user.id)
    plano = g.cliente_plano  # sem limite de lavouras: o plano libera acessos ao site (pedido do Alan, 07/11/2026)
    culturas = _culturas_cliente()
    form = request.form
    if request.method == "POST":
        grupos = [gr for gr in GRUPOS_CULTURA if gr in form.getlist("grupo_cultura")]
        loc = _locais_do_form(form, culturas, grupos)[0]
        nome = (form.get("nome") or "").strip()[:60]
        lat, lon = _coordenada(form.get("lat")), _coordenada(form.get("lon"))
        areas = [(c, a) for c, a, _g in loc["areas_grupo"]]
        erro = None
        if not nome:
            erro = "Dê um nome para a fazenda."
        elif not grupos:
            erro = "Escolha o tipo de cultura (Cereais, HF ou Outros)."
        elif not areas or any(a <= 0 for _c, a in areas):
            erro = "Marque as culturas e informe a área (ha) de cada uma."
        elif lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            erro = "Marque o local da fazenda no mapa."
        if erro:
            flash(erro, "error")
        else:
            area_total = sum(a for _c, a in areas)
            area_preco = _area_preco_grupos(grupos, loc["areas_grupo"])
            cad = models.get_cadastro_do_usuario(user_id) or {}
            area_antes = _area_preco_do_cliente(user_id) or 0
            ponto_id = models.criar_cliente_ponto(user_id, nome, lat, lon, "")
            models.set_culturas_do_ponto(ponto_id, ", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a in areas), area_total,
                                         (form.get("cidade") or "").strip()[:80], form.get("uf") or "")
            models.set_adicional_ponto(ponto_id, area_preco_ha=area_preco)
            # Toda lavoura vira fazenda estimada (interpolacao da regiao), sem
            # configuracao da OneAgro (pedido do Alan, 08/11/2026).
            site = _criar_fazenda_estimada_da_lavoura(user_id, ponto_id, nome, lat, lon, plano)
            _preencher_safras(site, areas)
            # A fazenda nova entra no total do cadastro (culturas, area e area do preco).
            somadas = dict((c, _area_de_texto(a)) for c, a in _culturas_com_area(cad.get("culturas")))
            for c, a in areas:
                somadas[c] = (somadas.get(c) or 0) + a
            tipos = [t for t in GRUPOS_CULTURA if t in (cad.get("grupo_cultura") or "").split(",") or t in grupos]
            models.somar_ao_cadastro(user_id, ", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a in somadas.items()),
                                     (cad.get("area_ha") or 0) + area_total, area_antes + area_preco, ",".join(tipos))
            mensagem, categoria = _cobrar_fazenda_adicional(user_id, ponto_id, area_antes, area_preco)
            flash(mensagem, categoria)
            return redirect(url_for("cliente_ponto", ponto_id=ponto_id))
    return render_template("cliente_ponto_novo.html", culturas=culturas, grupos=GRUPOS_CULTURA,
                           grupo_de={c: _grupo_da_cultura(c) for c in culturas}, ufs=UFS_BR, form=form)


def _plano_pago(plano):
    return bool(plano) and (plano["valor"] > 0 or bool(plano.get("preco_por_area")))


def _cobrar_fazenda_adicional(user_id, ponto_id, area_antes, area_nova):
    """Area a mais = cobranca adicional (pedido do Alan, 08/11/2026): o preco
    da area total nova pela Tabela de apoio menos o da area que o cliente ja'
    tinha, nas mesmas parcelas do plano, numa assinatura propria no Asaas.
    A fazenda tem 7 dias gratis; depois so' com pagamento. Free (ou plano
    ainda sem cobranca) nao cobra a mais. Devolve (mensagem, categoria)."""
    assinatura = models.get_assinatura(user_id) or {}
    plano = models.get_plano(assinatura["plano_id"]) if assinatura.get("plano_id") else None
    if not _plano_pago(plano) or not assinatura.get("asaas_subscription_id") or assinatura.get("status") == "cancelada":
        return "Fazenda adicionada.", "success"
    antes = preco_pela_area(area_antes) if area_antes else None
    depois = preco_pela_area(area_antes + area_nova)
    fim = models.fim_free_ponto(models.get_ponto_por_id(ponto_id))
    if not depois or depois["total_usd"] is None or (antes and antes["total_usd"] is None):
        models.set_adicional_ponto(ponto_id, adicional_status="sob_consulta")
        return (f"Fazenda adicionada. O valor da área a mais é sob consulta -- a OneAgro vai entrar em contato "
                f"({CONTATO_COMERCIAL['celular']}). Acesso liberado até {models.fmt_data_br(fim)}."), "success"
    extra_usd = round(depois["total_usd"] - ((antes or {}).get("total_usd") or 0), 2)
    if extra_usd <= 0:
        models.set_adicional_ponto(ponto_id, adicional_status="incluida")
        return "Fazenda adicionada, sem custo a mais.", "success"
    models.set_adicional_ponto(ponto_id, adicional_status="pendente", adicional_total=extra_usd, adicional_moeda=depois["moeda"])
    aviso = (f"Fazenda adicionada. Área a mais: {_dinheiro(extra_usd, depois['simbolo'])} por ano, em {plano['parcelas']}x. "
             f"Você tem acesso a ela até {models.fmt_data_br(fim)}; depois, só com o pagamento.")
    erro = _gerar_cobranca_adicional(user_id, ponto_id)
    if erro:
        return aviso + f" A cobrança será gerada depois ({erro}) -- veja em Assinatura.", "error"
    return aviso + " A fatura está em Assinatura.", "success"


def _gerar_cobranca_adicional(user_id, ponto_id):
    """Cria no Asaas a assinatura da fazenda adicional (mesmo ciclo do plano,
    U$ convertido pela cotacao do dia). Devolve None ou o motivo da falha."""
    if not asaas.configurado():
        return "pagamento online ainda não disponível"
    assinatura = models.get_assinatura(user_id) or {}
    plano = models.get_plano(assinatura["plano_id"]) if assinatura.get("plano_id") else None
    ponto = models.get_ponto_por_id(ponto_id)
    if not plano or not ponto or not assinatura.get("asaas_customer_id") or not ponto.get("adicional_total"):
        return "assinatura sem cobrança no Asaas"
    total = ponto["adicional_total"]
    if (ponto.get("adicional_moeda") or "USD") == "USD":
        cot = cotacao.dolar()
        if not cot:
            return "cotação do dólar indisponível no momento"
        total = round(total * cot["valor"], 2)
    parcela = round(total / plano["parcelas"], 2)
    try:
        sub_id = asaas.criar_assinatura(
            assinatura["asaas_customer_id"], parcela, plano["ciclo"],
            f"OneAgro Monitor - fazenda adicional {ponto['nome']} ({_fmt_ha(ponto.get('area_preco_ha') or 0)} ha)",
            _hoje_cuiaba().isoformat(), f"fazenda:{ponto_id}", None, assinatura.get("forma_pagamento"),
        )
        models.set_adicional_ponto(ponto_id, adicional_subscription_id=sub_id, adicional_status="pendente")
        for pagamento in asaas.pagamentos_da_assinatura(sub_id):
            models.registrar_pagamento(user_id, pagamento["id"], pagamento.get("value"), pagamento.get("status"),
                                       pagamento.get("dueDate"), pagamento.get("invoiceUrl"), sub_id, ponto_id)
    except asaas.AsaasErro as e:
        print(f"[fazenda adicional] cliente {user_id}, fazenda {ponto_id}: {e}")
        return str(e)
    return None


def _situacao_adicional(ponto):
    """Texto curto da cobranca da fazenda adicional (None = coberta pelo plano)."""
    status = ponto.get("adicional_status")
    if status in models.ADICIONAL_COBERTA:
        return None
    hoje = _hoje_cuiaba().isoformat()
    if (ponto.get("adicional_pago_ate") or "") >= hoje:
        return {"chave": "paga", "texto": f"Paga até {models.fmt_data_br(ponto['adicional_pago_ate'])}"}
    fim = models.fim_free_ponto(ponto)
    if fim >= hoje:
        return {"chave": "free", "texto": f"Aguardando pagamento -- acesso até {models.fmt_data_br(fim)}"}
    return {"chave": "bloqueada", "texto": "Bloqueada -- falta o pagamento"}


def _nome_fazenda_cliente(user_id, nome, username):
    """Com grupo economico no cadastro: "Grupo Mauro - Faz Mourao" no
    relatorio (pedido do Alan, 08/11/2026); sem ele, "<fazenda> (<usuario>)"."""
    grupo = ((models.get_cadastro_do_usuario(user_id) or {}).get("grupo_economico") or "").strip()
    return f"{grupo} - {nome}" if grupo else f"{nome} ({username})"


def _renomear_fazenda_cliente(user_id, ponto, username, lat=None, lon=None):
    """Acerta nome (e local) da fazenda estimada depois que o cliente edita
    a fazenda ou o grupo economico. Devolve o site_name final."""
    site = ponto.get("site_name")
    vf = models.get_virtual_farm(site) if site and not ponto.get("vinculada") else None
    if not vf:
        return site
    lat = vf["lat"] if lat is None else lat
    lon = vf["lon"] if lon is None else lon
    base = _nome_fazenda_cliente(user_id, ponto["nome"], username)
    for tentativa in range(1, 20):
        nome = base if tentativa == 1 else f"{base} {tentativa}"
        if nome == vf["nome"] and (lat, lon) == (vf["lat"], vf["lon"]):
            return site
        try:
            novo = models.update_virtual_farm(site, nome, lat, lon, vf["raio_km"],
                                              countries.detectar_pais_por_coordenada(lat, lon), vf.get("tipo") or "doenca")
        except sqlite3.IntegrityError:
            continue
        models.ligar_ponto_a_fazenda(ponto["id"], novo)
        return novo
    return site


def _recalcular_cadastro(user_id):
    """Total do cadastro (culturas, area, area do preco, tipos) = soma das
    fazendas do cliente, depois de uma edicao."""
    pontos = [p for p in models.get_cliente_pontos(user_id) if p.get("culturas")]
    if not pontos:
        return
    somadas, tipos = {}, set()
    for p in pontos:
        for c, a in _culturas_com_area(p["culturas"]):
            somadas[c] = somadas.get(c, 0) + _area_de_texto(a)
            tipos.add(_grupo_da_cultura(c))
    models.atualizar_dados_cadastro(
        user_id, culturas=", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a in somadas.items()),
        area_ha=sum(p.get("area_ha") or 0 for p in pontos),
        area_preco_ha=sum((p.get("area_preco_ha") or p.get("area_ha") or 0) for p in pontos),
        grupo_cultura=",".join(t for t in GRUPOS_CULTURA if t in tipos),
        empresa=pontos[0]["nome"], cidade=pontos[0].get("cidade") or "", uf=pontos[0].get("uf") or "")


def _criar_fazenda_estimada_da_lavoura(user_id, ponto_id, nome, lat, lon, plano, username=None):
    """Mesmo processo do Mapa Interpolado (`adicionar_ponto_virtual`): fazenda
    estimada no local da lavoura, com o raio do plano, liberada so' pro
    cliente dono dela. Nome com o usuario pra nao colidir com outro cliente."""
    username = username or current_user.username
    base = _nome_fazenda_cliente(user_id, nome, username)
    for tentativa in range(1, 20):
        nome_fazenda = base if tentativa == 1 else f"{base} {tentativa}"
        try:
            site_name = models.create_virtual_farm(
                nome_fazenda, lat, lon, _raio_cliente(models.uf_do_cliente_ponto(ponto_id), plano), criado_por=username,
                country_code=countries.detectar_pais_por_coordenada(lat, lon), tipo="doenca",
            )
        except sqlite3.IntegrityError:
            continue
        models.liberar_fazenda_para_usuario(user_id, site_name)
        models.ligar_ponto_a_fazenda(ponto_id, site_name)
        # Ja' entra na Programacao de Envios (agenda padrao do create_virtual_farm)
        # com o proprio cliente recebendo (pedido do Alan, 08/11/2026).
        models.receber_relatorio_da_fazenda(user_id, site_name)
        return site_name
    return None


def _area_de_texto(texto):
    """"1.200 ha" / "50,5 ha" -> 1200.0 / 50.5 (0 sem numero)."""
    return _area_txt((texto or "").replace("ha", ""))


def _pares_cultura_area(ponto, cadastro=None):
    """[(cultura, area)] de uma area monitorada: culturas do local (cadastro
    com varios locais); senao a cultura unica do ponto; senao as culturas
    do cadastro do cliente."""
    if ponto.get("culturas"):
        return [(c, _area_de_texto(a)) for c, a in _culturas_com_area(ponto["culturas"])]
    if ponto.get("cultura"):
        return [(ponto["cultura"], 1.0)]
    return [(c, _area_de_texto(a)) for c, a in _culturas_com_area((cadastro or {}).get("culturas"))]


def _preencher_safras(site_name, pares):
    """Safra / 2a Safra / 3a Safra da fazenda com as 3 culturas de maior area
    (pedido do Alan, 08/11/2026) -- e' o que a aba Manejos edita e o que a
    Recomendacoes filtra. So' culturas da lista do site; nunca sobrescreve
    fazenda que ja' tem cultura em alguma safra. Devolve as culturas usadas."""
    if not site_name:
        return []
    ja = models.get_all_farm_culturas()
    if any((site_name, s) in ja for s, _ in models.SAFRAS):
        return []
    ativas = set(models.get_culturas_ativas())
    total = {}
    for cultura, area in pares:
        if cultura in ativas:
            total[cultura] = total.get(cultura, 0) + (area or 0)
    top = sorted(total, key=lambda c: -total[c])[:len(models.SAFRAS)]
    for (safra, _rotulo), cultura in zip(models.SAFRAS, top):
        models.set_farm_cultura(site_name, safra, cultura)
    return top


def _criar_fazendas_das_lavouras_antigas():
    """Lavouras de clientes de antes da regra "toda lavoura vira fazenda"
    (pedido do Alan, 08/11/2026): cria a fazenda estimada de cada uma que
    ainda nao tem, e garante que o cliente ve e recebe os relatorios das
    que ja' tinham. Roda na subida do site; idempotente (so' mexe no que
    falta). Devolve quantas fazendas criou."""
    criadas = 0
    for cliente in models.get_all_clientes():
        try:
            # raio do plano que vale hoje; sem acesso, o do plano escolhido; sem nenhum, 50 km
            plano = _acesso_do_cliente(cliente["id"])[0] or (
                models.get_plano(cliente["plano_id"]) if cliente.get("plano_id") else None)
            pontos = models.get_cliente_pontos(cliente["id"])
            cadastro = models.get_cadastro_do_usuario(cliente["id"]) if len(pontos) == 1 else None
            for ponto in pontos:
                if ponto.get("site_name") and models.get_virtual_farm(ponto["site_name"]):
                    models.liberar_fazenda_para_usuario(cliente["id"], ponto["site_name"])
                    models.receber_relatorio_da_fazenda(cliente["id"], ponto["site_name"])
                    _preencher_safras(ponto["site_name"], _pares_cultura_area(ponto, cadastro))
                    continue
                site = _criar_fazenda_estimada_da_lavoura(cliente["id"], ponto["id"], ponto["nome"], ponto["lat"],
                                                          ponto["lon"], plano, username=cliente["username"])
                if site:
                    criadas += 1
                    _preencher_safras(site, _pares_cultura_area(ponto, cadastro))
        except Exception as e:  # um cliente com problema nao trava a subida do site
            print(f"[lavouras antigas] cliente {cliente.get('id')}: {e}")
    if criadas:
        print(f"[lavouras antigas] {criadas} fazenda(s) estimada(s) criada(s)")
    return criadas


def _culturas_cliente():
    return models.get_culturas_ativas()


@app.route("/app/pontos/<int:ponto_id>")
@cliente_required
def cliente_ponto(ponto_id):
    ponto = models.get_cliente_ponto(int(current_user.id), ponto_id)
    if not ponto:
        abort(404)
    # So' os dados da fazenda (pedido do Alan, 08/11/2026); bloqueada = aviso da
    # cobranca da fazenda adicional sem pagamento depois dos 7 dias.
    return render_template("cliente_ponto.html", ponto=ponto, bloqueado=not models.ponto_liberado(ponto),
                           culturas_lista=_culturas_com_area(ponto.get("culturas")))


@app.route("/app/pontos/<int:ponto_id>/editar", methods=["GET", "POST"])
@cliente_required
def cliente_ponto_editar(ponto_id):
    """Editar tudo da fazenda (nome, cidade/UF, tipo, culturas e areas, local) --
    pedido do Alan, 08/11/2026: corrigir o que foi digitado errado."""
    from werkzeug.datastructures import MultiDict
    user_id = int(current_user.id)
    ponto = models.get_cliente_ponto(user_id, ponto_id)
    if not ponto:
        abort(404)
    culturas = _culturas_cliente()
    form = request.form
    if request.method == "POST":
        grupos = [gr for gr in GRUPOS_CULTURA if gr in form.getlist("grupo_cultura")]
        loc = _locais_do_form(form, culturas, grupos)[0]
        nome = (form.get("nome") or "").strip()[:60]
        lat, lon = _coordenada(form.get("lat")), _coordenada(form.get("lon"))
        if ponto.get("vinculada"):  # fazenda da BioScout/Mapas de Estudo: o local nao muda pelo app
            lat, lon = ponto["lat"], ponto["lon"]
        areas = [(c, a) for c, a, _g in loc["areas_grupo"]]
        erro = None
        if not nome:
            erro = "Dê um nome para a fazenda."
        elif not grupos:
            erro = "Escolha o tipo de cultura (Cereais, HF ou Outros)."
        elif not areas or any(a <= 0 for _c, a in areas):
            erro = "Marque as culturas e informe a área (ha) de cada uma."
        elif lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            erro = "Marque o local da fazenda no mapa."
        autosave = request.headers.get("X-Autosave") == "1"
        if erro:
            if autosave:
                return jsonify(ok=False, erro=erro)
            flash(erro, "error")
        else:
            models.editar_cliente_ponto(
                ponto_id, nome, lat, lon, ", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a in areas),
                sum(a for _c, a in areas), _area_preco_grupos(grupos, loc["areas_grupo"]),
                (form.get("cidade") or "").strip()[:80], form.get("uf") or "")
            _renomear_fazenda_cliente(user_id, models.get_cliente_ponto(user_id, ponto_id), current_user.username, lat, lon)
            _recalcular_cadastro(user_id)
            if autosave:
                return jsonify(ok=True)
            flash("Fazenda atualizada.", "success")
            return redirect(url_for("cliente_ponto", ponto_id=ponto_id))
    else:
        pares = _culturas_com_area(ponto.get("culturas")) if ponto.get("culturas") else (
            [(ponto["cultura"], "")] if ponto.get("cultura") else [])
        dados = [("nome", ponto["nome"]), ("cidade", ponto.get("cidade") or ""), ("uf", ponto.get("uf") or ""),
                 ("lat", f"{ponto['lat']:.6f}"), ("lon", f"{ponto['lon']:.6f}")]
        tipos = set()
        for c, a in pares:
            area = str(_area_de_texto(a) or "").replace(".0", "") if a else ""
            if c in culturas:
                dados += [("culturas", c), (f"area_cultura__{c}", area)]
                tipos.add(_grupo_da_cultura(c))
            else:
                dados += [("cultura_outra", c), ("area_outra", area)]
                tipos.add("hf")
        dados += [("grupo_cultura", t) for t in GRUPOS_CULTURA if t in tipos]
        form = MultiDict(dados)
    return render_template("cliente_ponto_novo.html", culturas=culturas, grupos=GRUPOS_CULTURA,
                           grupo_de={c: _grupo_da_cultura(c) for c in culturas}, ufs=UFS_BR, form=form, editar=ponto)


@app.route("/app/pontos/<int:ponto_id>/excluir", methods=["POST"])
@cliente_required
def cliente_ponto_excluir(ponto_id):
    ponto = models.get_cliente_ponto(int(current_user.id), ponto_id)
    if ponto and ponto.get("vinculada"):
        flash(f"Essa fazenda foi ligada pela OneAgro -- para tirar, fale com {CONTATO_COMERCIAL['celular']}.", "error")
        return redirect(url_for("cliente_ponto", ponto_id=ponto_id))
    if ponto and ponto.get("adicional_subscription_id") and ponto.get("adicional_status") != "cancelada":
        try:
            asaas.cancelar_assinatura(ponto["adicional_subscription_id"])
        except asaas.AsaasErro as e:
            flash(f"Não foi possível cancelar a cobrança dessa fazenda agora ({e}). Tente de novo em alguns minutos.", "error")
            return redirect(url_for("cliente_ponto", ponto_id=ponto_id))
    models.excluir_cliente_ponto(int(current_user.id), ponto_id)
    return redirect(url_for("cliente_home"))


@app.route("/app/relatorios")
@cliente_required
def cliente_relatorios():
    """Aba Relatorios (pedido do Alan, 08/11/2026): o relatorio em texto de UMA
    fazenda por vez, com cabecalho destacado, pronto pra encaminhar pelo
    WhatsApp (enviar, copiar ou baixar .txt)."""
    # Um cartao recolhido por fazenda (mesmo modelo de Manejos, pedido do Alan,
    # 08/11/2026); o texto so' e' montado quando o cartao abre (/app/relatorios/<id>.txt).
    pontos = [p for p in models.get_cliente_pontos(int(current_user.id)) if models.ponto_liberado(p) and p.get("site_name")]
    for p in pontos:
        p["nome_exibicao"] = _nome_exibicao(p["site_name"])
    return render_template("cliente_relatorios.html", pontos=pontos)


@app.route("/app/relatorios/<int:ponto_id>.txt")
@cliente_required
def cliente_relatorio_txt(ponto_id):
    ponto = models.get_cliente_ponto(int(current_user.id), ponto_id)
    if not ponto or not ponto.get("site_name") or not models.ponto_liberado(ponto):
        abort(404)
    cabecalhos = {} if request.args.get("ver") else {
        "Content-Disposition": f'attachment; filename="{_nome_arquivo("Relatorio", "txt", _nome_exibicao(ponto["site_name"]))}"'}
    return Response(_texto_relatorio_cliente(ponto), mimetype="text/plain; charset=utf-8", headers=cabecalhos)


def _texto_relatorio_cliente(ponto):
    return _texto_relatorio(ponto["site_name"])


@app.route("/app/relatorios/todos.txt")
@cliente_required
def cliente_relatorios_todos_txt():
    """Todos os relatorios numa mensagem so': um cabecalho e as fazendas em
    seguida (pedido do Alan, 08/11/2026)."""
    user_id = int(current_user.id)
    pontos = [p for p in models.get_cliente_pontos(user_id) if models.ponto_liberado(p) and p.get("site_name")]
    texto = _juntar_relatorios([_texto_relatorio(p["site_name"]) for p in pontos])
    cabecalhos = {} if request.args.get("ver") else {
        "Content-Disposition": f'attachment; filename="{_nome_arquivo("Relatorios", "txt")}"'}
    return Response(texto, mimetype="text/plain; charset=utf-8", headers=cabecalhos)


@app.route("/app/regiao")
@cliente_required
def cliente_regiao():
    """Aba "Graficos" do app (ex-"Regiao", pedido do Alan, 08/11/2026): filtro
    por cultura no topo; tabela de favorabilidade climatica de todas as
    doencas cadastradas (hoje + 5 dias) e, com o recurso "graficos_app"
    (Premium), os graficos de esporos/favorabilidade de 7 dias + 5 de previsao."""
    plano = g.cliente_plano
    pontos = [p for p in models.get_cliente_pontos(int(current_user.id)) if models.ponto_liberado(p)]
    ponto = next((p for p in pontos if str(p["id"]) == request.args.get("fazenda")), pontos[0] if pontos else None)
    culturas = _culturas_do_cliente(int(current_user.id), pontos)
    cultura = request.args.get("cultura", "")
    cultura = cultura if cultura in culturas else ""
    riscos, datas = [], []
    if ponto:
        # Filtro previo: so' doencas das culturas do cadastro do cliente (pedido do Alan, 08/11/2026).
        riscos = _favorabilidade_ponto(ponto, _weather_ponto_cliente(ponto), [cultura] if cultura else culturas)
        # Doenca sem leitura recente de esporos nas estacoes do raio = "(-) Sem medicao" (pedido do Alan, 08/11/2026).
        medidas = {c["doenca_en"] for c in _cards_ponto_cliente(ponto, plano)[0]}
        for d in riscos:
            d["sem_medicao"] = d["doenca_en"] not in medidas
        for d in riscos:
            for p in d.get("previsao_risco") or []:
                if p["data_fmt"] not in datas:
                    datas.append(p["data_fmt"])
    com_graficos = "graficos_app" in plano["recursos"] and bool(ponto and ponto.get("site_name"))
    return render_template(
        "cliente_regiao.html", plano=plano, pontos=pontos, ponto=ponto, culturas=culturas, cultura=cultura,
        riscos=riscos, datas=datas, com_graficos=com_graficos,
        grupos=_agrupar_por_cultura(riscos, [cultura] if cultura else culturas),
        doencas_da_cultura=[d["doenca_en"] for _c, lista in _agrupar_por_cultura(riscos, [cultura] if cultura else culturas)
                            for d in lista],
        inicio=(_hoje_cuiaba() - timedelta(days=6)).isoformat(), fim=_hoje_cuiaba().isoformat(),
    )


def _agrupar_por_cultura(riscos, culturas):
    """[(cultura, [doencas])] na ordem das culturas do cliente (pedido do Alan,
    08/11/2026); doenca de mais de uma cultura fica so' na 1a. Sem cultura
    nenhuma do cliente: um grupo so' sem titulo."""
    if not culturas:
        return [("", riscos)] if riscos else []
    doenca_culturas = models.get_doenca_culturas()
    grupos, usadas = [], set()
    for c in culturas:
        lista = [d for d in riscos if d["doenca_en"] not in usadas and c in doenca_culturas.get(d["doenca_en"], set())]
        usadas |= {d["doenca_en"] for d in lista}
        if lista:
            grupos.append((c, lista))
    return grupos


def _culturas_do_cliente(user_id, pontos):
    """Culturas que o cliente marcou (cadastro + fazendas), so' as da lista do site."""
    ativas = set(models.get_culturas_ativas())
    # na ordem do cliente: as do cadastro primeiro, depois as das fazendas
    ordem = [c for c, _a in _culturas_com_area((models.get_cadastro_do_usuario(user_id) or {}).get("culturas"))]
    for p in pontos:
        ordem += [c for c, _a in _pares_cultura_area(p)]
    vistas = []
    for c in ordem:
        if c in ativas and c not in vistas:
            vistas.append(c)
    return vistas


def _favorabilidade_ponto(ponto, weather, culturas=None):
    """Favorabilidade climatica (hoje + 5 dias) das doencas cadastradas com
    germinacao, do pais da fazenda; com `culturas`, so' as doencas marcadas
    pra alguma delas (sem nenhuma cultura do cliente, todas). Na ordem da aba Doencas."""
    info = _disease_info_cached()
    doenca_culturas = models.get_doenca_culturas()
    doenca_paises = models.get_doenca_paises()
    pais = countries.get_country(countries.detectar_pais_por_coordenada(ponto["lat"], ponto["lon"]))["nome"]
    cards = [
        {"doenca_en": en, "doenca": d["nome_pt"]} for en, d in info.items()
        if (not culturas or doenca_culturas.get(en, set()) & set(culturas))
        and (not doenca_paises.get(en) or pais in doenca_paises[en])
    ]
    riscos = _build_riscos_climaticos_sem_leitura(cards)
    for d in riscos:
        d["risco"] = _calc_risco_germinacao(d, weather)
        d["previsao_risco"] = _calc_previsao_risco_germinacao(d, weather)
    traducoes = models.get_all_disease_translations()
    riscos.sort(key=lambda d: _chave_alfabetica(traducoes.get(d["doenca_en"], {}).get("nome_cientifico") or d["doenca"]))
    return riscos


def _cards_ponto_cliente(ponto, plano):
    """Esporos estimados no ponto (IDW das fazendas reais ativas dentro do
    raio do plano), ja' filtrados pela cultura da lavoura e sem leitura
    velha demais. Devolve (cards, n_estacoes)."""
    chave = f"cliente-ponto:{ponto['id']}"
    cards_reais = get_dashboard_data(None, _load_translations())
    ocultas = models.get_deactivated_site_names()
    coords_reais = {s: c for s, c in data_reader.read_site_coordinates().items() if s not in ocultas}
    cards, vizinhas = virtual_farms.interpolar_cards(ponto["lat"], ponto["lon"], _raio_cliente(ponto.get("uf"), plano),
                                                     cards_reais, coords_reais)
    corte = (_hoje_cuiaba() - timedelta(days=DADOS_BLOQUEIO_DIAS)).isoformat()
    cards = [c for c in cards if c.get("data") and c["data"] >= corte]
    cultura = ponto["cultura"] or CULTURA_TODOS
    cards = _filter_cards_by_cultura(
        {chave: cards}, {(chave, "app"): {"cultura": cultura}}, models.get_doenca_culturas(), safra="app",
    )[chave]
    return cards, len(vizinhas)


def _weather_ponto_cliente(ponto):
    chave = f"cliente-ponto:{ponto['id']}"
    return _get_weather_for_site(chave, {chave: (ponto["lat"], ponto["lon"])})


def _resumo_ponto_cliente(ponto, plano):
    """Linha curta da lista de lavouras (sem buscar clima -- a lista abre
    rapido mesmo com varias lavouras)."""
    if not set(plano["recursos"]) & {"esporos", "fungicidas"}:
        return None
    cards, _n = _cards_ponto_cliente(ponto, plano)
    return {
        "perigo": sum(1 for c in cards if c["status"] == "Perigo"),
        "atencao": sum(1 for c in cards if c["status"] == "Atencao"),
        "total": len(cards),
    }


# --- Plano de cada fazenda (pedido do Alan, 09/11/2026) ----------------------
# Fazenda REAL (estacao BioScout) = Inteligencia; fazenda de cliente = o plano
# que vale hoje pra ele; fazenda do Mapas de Estudo = o plano que o Master
# escolheu (com ou sem cobranca no Asaas); senao "Sem plano".

def _data_br4(iso):
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso and len(iso) >= 10 else (iso or "")


def _plano_proprio_da_fazenda(site):
    """(plano, validade) gravado na propria fazenda pelo Mapas de Estudo (`planos_fazenda`), ou None."""
    if has_app_context():
        if "_planos_proprios" not in g:
            g._planos_proprios = models.get_planos_fazendas()
            g._planos_por_id = {p["id"]: p for p in models.get_planos()}
        pf, planos = g._planos_proprios.get(site), g._planos_por_id
    else:
        pf, planos = models.get_planos_fazendas().get(site), {p["id"]: p for p in models.get_planos()}
    plano = planos.get(pf.get("plano_id")) if pf else None
    return (plano, pf.get("validade") or None) if plano else None


def _plano_da_fazenda(site):
    """{"nome", "validade" (ISO ou None), "texto", "chave": ok|aguardando|vencido|sem_plano}.
    Fazenda REAL = Inteligencia; o plano e a validade vem do cadastro (cliente)
    que ela pertence (Gerenciar Clientes); fazenda sem cadastro = sem plano
    (a real fica Inteligencia, sem validade)."""
    cache = g.setdefault("_planos_fazendas", {}) if has_app_context() else {}
    if site in cache:
        return cache[site]
    info = {"nome": None, "validade": None, "texto": "Sem plano", "chave": "sem_plano"}
    real = site not in models.virtual_farm_site_names()
    dono = models.donos_das_fazendas_clientes().get(site)
    if dono:
        acessos = g.setdefault("_acesso_donos", {})
        if dono not in acessos:
            acessos[dono] = (_acesso_do_cliente(dono), models.get_assinatura(dono))
        (plano, liberada, free_ate), assinatura = acessos[dono]
        if plano or real:
            fim = free_ate if free_ate else models.acesso_ate(assinatura)
            info = {"nome": models.PLANO_FAZENDA_REAL if real else plano["nome"], "validade": fim,
                    "chave": "ok" if liberada or free_ate else "vencido"}
    elif _plano_proprio_da_fazenda(site):
        # Plano e cortesia escolhidos no Mapas de Estudo (pedido do Alan, 23/11/2026).
        plano, validade = _plano_proprio_da_fazenda(site)
        info = {"nome": plano["nome"], "validade": validade,
                "chave": "vencido" if validade and validade < _hoje_cuiaba().isoformat() else "ok"}
    elif real:
        info = {"nome": models.PLANO_FAZENDA_REAL, "validade": None, "chave": "ok"}
    if info["nome"]:
        if info["chave"] == "aguardando":
            info["texto"] = f"{info['nome']} · aguardando pagamento"
        elif info["validade"] and info["chave"] == "vencido":
            info["texto"] = f"{info['nome']} · venceu em {_data_br4(info['validade'])}"
        elif info["validade"]:
            info["texto"] = f"{info['nome']} · até {_data_br4(info['validade'])}"
        else:
            info["texto"] = info["nome"]
    cache[site] = info
    return info


_COR_SELO_PLANO = {"ok": "bg-success-subtle text-success-emphasis border border-success-subtle",
                   "aguardando": "bg-warning-subtle text-warning-emphasis border border-warning-subtle",
                   "vencido": "bg-danger-subtle text-danger-emphasis border border-danger-subtle",
                   "sem_plano": "bg-light text-secondary border"}


@app.template_global()
def selo_plano(site):
    """Selo "Plano · validade" na frente do nome da fazenda (Alertas, Manejos,
    Recomendacoes -- pedido do Alan, 09/11/2026)."""
    info = _plano_da_fazenda(site)
    return Markup('<span class="badge rounded-pill fw-normal selo-plano {}" title="Plano da fazenda">{}</span>').format(
        _COR_SELO_PLANO[info["chave"]], info["texto"])


@app.route("/webhooks/asaas", methods=["POST"])
def asaas_webhook():
    """Eventos do Asaas (pagamento criado/confirmado/vencido/estornado,
    assinatura excluida). Sempre responde 200 pra evento valido -- o Asaas
    pausa a fila inteira de webhooks se o endpoint devolver erro."""
    token = asaas.token_webhook()
    if not token or not secrets.compare_digest(request.headers.get("asaas-access-token", ""), token):
        abort(401)
    evento = request.get_json(silent=True) or {}
    tipo = evento.get("event", "")
    pagamento = evento.get("payment")
    ponto = None
    if pagamento:
        # Cobranca de fazenda adicional (pedido do Alan, 08/11/2026): so' libera aquela fazenda.
        ponto = models.get_ponto_por_subscription(pagamento.get("subscription") or "")
        ref = pagamento.get("externalReference") or ""
        if not ponto and ref.startswith("fazenda:") and ref[8:].isdigit():
            ponto = models.get_ponto_por_id(int(ref[8:]))
    plano_fazenda = None
    if pagamento and not ponto:
        # Plano de fazenda do Mapas de Estudo (pedido do Alan, 09/11/2026).
        plano_fazenda = models.plano_fazenda_por_subscription(pagamento.get("subscription") or "")
        ref = pagamento.get("externalReference") or ""
        if not plano_fazenda and ref.startswith("estudo:") and ref[7:].isdigit():
            plano_fazenda = models.plano_fazenda_por_id(int(ref[7:]))
    if ponto:
        status = "DELETED" if tipo == "PAYMENT_DELETED" else pagamento.get("status")
        models.registrar_pagamento(
            ponto["user_id"], pagamento["id"], pagamento.get("value"), status,
            pagamento.get("dueDate"), pagamento.get("invoiceUrl"), pagamento.get("subscription"), ponto["id"],
        )
    elif plano_fazenda:
        models.registrar_pagamento_plano_fazenda(
            plano_fazenda["id"], pagamento.get("status"), pagamento.get("dueDate"), pagamento.get("invoiceUrl"))
    elif pagamento:
        assinatura = models.get_assinatura_por_subscription(pagamento.get("subscription") or "")
        if not assinatura:
            ref = pagamento.get("externalReference") or ""
            if ref.startswith("cliente:") and ref[8:].isdigit():
                assinatura = models.get_assinatura(int(ref[8:]))
        if assinatura:
            status = "DELETED" if tipo == "PAYMENT_DELETED" else pagamento.get("status")
            models.registrar_pagamento(
                assinatura["user_id"], pagamento["id"], pagamento.get("value"), status,
                pagamento.get("dueDate"), pagamento.get("invoiceUrl"), pagamento.get("subscription"),
            )
    elif tipo in ("SUBSCRIPTION_DELETED", "SUBSCRIPTION_INACTIVATED"):
        sub_id = (evento.get("subscription") or {}).get("id") or ""
        assinatura = models.get_assinatura_por_subscription(sub_id)
        ponto = models.get_ponto_por_subscription(sub_id)
        plano_fazenda = models.plano_fazenda_por_subscription(sub_id)
        if plano_fazenda:
            models.salvar_plano_fazenda(plano_fazenda["site_name"], status="cancelada")
        elif ponto:
            models.set_adicional_ponto(ponto["id"], adicional_status="cancelada")
        elif assinatura:
            models.atualizar_assinatura(assinatura["user_id"], status="cancelada")
    return jsonify({"ok": True})


def _extras_do_cliente(user_id, pontos, so_do_cliente=False):
    """Pessoas que recebem o relatorio do cliente, com o nome das areas de
    cada uma: [{"id", "nome", "telefone", "areas": [nome], "ponto_ids"}].
    `so_do_cliente`: so' as que ele indicou (os 2 contatos do app)."""
    ids = models.site_ids_por_nome([pt.get("site_name") for pt in pontos])
    por_site_id = {ids[pt["site_name"]]: pt for pt in pontos if pt.get("site_name") in ids}
    extras = []
    for sub in models.get_owner_subordinados(user_id):
        if so_do_cliente and not sub["pelo_cliente"]:
            continue
        dele = [por_site_id[i] for i in sub["site_ids"] if i in por_site_id]
        extras.append({"id": sub["id"], "nome": sub["nome"], "telefone": sub["telefone"],
                       "areas": [pt["nome"] for pt in dele], "ponto_ids": [pt["id"] for pt in dele]})
    return extras


def _situacao_cliente(cl):
    """{"chave": ativo|free|bloqueado|sem_plano, "texto", "formato"} da
    assinatura do cliente, pelo plano que vale hoje (`_acesso_do_cliente`)."""
    plano, liberada, free_ate = _acesso_do_cliente(cl["id"])
    hoje = _hoje_cuiaba().isoformat()
    if not cl.get("plano_id"):
        chave, texto = "sem_plano", "Ainda não escolheu o plano"
    elif free_ate:
        chave, texto = "free", f"Usando o Essencial até {models.fmt_data_br(free_ate)} (aguardando pagamento)"
    elif liberada and (cl.get("pago_ate") or "") >= hoje:
        chave, texto = "ativo", f"Pago até {models.fmt_data_br(cl['pago_ate'])}"
    elif liberada:
        fim = cl.get("cortesia_ate") or ""
        gratis = plano and plano["valor"] <= 0 and not plano.get("preco_por_area")
        chave = "free" if gratis else "ativo"
        texto = "Sem prazo" if fim == models.SEM_PRAZO else (
            f"{'Essencial' if gratis else 'Cortesia'} até {models.fmt_data_br(fim)}")
    else:
        fim = models.acesso_ate(cl)
        chave, texto = "bloqueado", f"Bloqueado{' desde ' + models.fmt_data_br(fim) if fim else ''} -- sem pagamento"
    formato = "texto + PDF" if liberada else "nenhum"  # igual pra todo cliente (14/11/2026)
    return {"chave": chave, "texto": texto, "formato": formato}


def _pessoas_para_gerenciar():
    """Cartoes das pessoas (cadastros do site + clientes do app) com assinatura, areas, fazendas e o
    que falta -- mostrados na aba Usuarios (pedido do Alan, 23/11/2026; antes em Gerenciar Clientes).
    Devolve (pessoas, fazendas sem cadastro)."""
    cadastros = models.get_cadastros()
    clientes = {c["id"]: c for c in models.get_all_clientes()}
    pessoas = []
    for c in cadastros:
        cliente = clientes.pop(c["user_id"], None)
        pessoas.append({**c, "cliente": cliente, "data": c["criado_em"]})
    for cliente in clientes.values():  # clientes de antes do cadastro direto
        pessoas.append({
            "user_id": cliente["id"], "username": cliente["username"], "nome_completo": "", "email": cliente["email"],
            "telefone": cliente["telefone"], "tipo": "cliente", "perfil": "", "visto": 1, "conta_existe": 1,
            "cliente": cliente, "data": cliente["criado_em"] or "",
        })
    pessoas.sort(key=lambda p: p["data"] or "", reverse=True)
    # Sinal de celular em cada local com coordenada da pessoa: lavouras
    # (cliente do app) e fazendas ja' liberadas pra ela -- so' no Brasil.
    coords = _coords_all()
    paises = models.get_all_site_countries()
    cot = cotacao.dolar()
    planos_por_id = {pl["id"]: pl for pl in models.get_planos()}
    for p in pessoas:
        # Preco pela area do cadastro, na faixa da tabela de apoio (Planos e Valores).
        area_preco = p.get("area_preco_ha") or p.get("area_ha")
        p["preco_area"] = preco_pela_area(area_preco, cot) if p.get("tipo") == "cliente" else None
        p["area_preco"] = area_preco
        cl = p.get("cliente")
        p["plano_cliente"] = _plano_para_area(planos_por_id.get(cl["plano_id"]), area_preco, cot) if cl and cl.get("plano_id") else None
        # R$ por ha/ano pela area plantada total (pedido do Alan, 08/11/2026), igual aos cartoes de plano
        pc = p["plano_cliente"]
        total_brl = None
        if pc and not pc.get("sob_consulta") and pc["valor"] > 0:
            total_brl = pc["valor"] * cot["valor"] if pc.get("moeda") == "USD" and cot else (pc["valor"] if pc.get("moeda") != "USD" else None)
        p["por_ha_ano"] = total_brl / float(p["area_ha"]) if total_brl and p.get("area_ha") else None
        p["culturas_lista"] = _culturas_com_area(p.get("culturas"))
        # Situacao da assinatura em palavras + formato do relatorio pelo plano
        # que vale agora (Gerenciar Clientes atualizado -- pedido do Alan, 08/11/2026).
        if cl:
            p["situacao"] = _situacao_cliente(cl)
        # Areas monitoradas (ex-"lavouras"), cada uma com a fazenda estimada e o sinal
        pontos = models.get_cliente_pontos(p["user_id"])
        p["areas"] = [{**pt, "sinal": sinal_celular.estimar(pt["lat"], pt["lon"], buscar_frequencias=False)
                       if _no_brasil(pt["lat"], pt["lon"]) else None, "adicional": _situacao_adicional(pt)} for pt in pontos]
        das_areas = {pt["site_name"] for pt in pontos if pt.get("site_name")}
        p["extras"] = _extras_do_cliente(p["user_id"], pontos)
        locais = [(pt["lat"], pt["lon"]) for pt in pontos if _no_brasil(pt["lat"], pt["lon"])]
        outras = [(_nome_exibicao(s), *coords[s]) for s in models.get_user_permitted_site_names(p["user_id"])
                  if s not in das_areas and s in coords and paises.get(s, countries.DEFAULT_COUNTRY) == countries.DEFAULT_COUNTRY]
        locais += [(lat, lon) for _n, lat, lon in outras]
        p["sinal_locais"] = [(nome, sinal_celular.estimar(lat, lon, buscar_frequencias=False)) for nome, lat, lon in outras]
        sinal_celular.buscar_frequencias_em_segundo_plano(
            [(lat, lon) for lat, lon in locais if sinal_celular.frequencias_salvas(lat, lon) is None])
    sem_cadastro = [_dados_da_fazenda(s, f"livre_{i}") for i, s in enumerate(_fazendas_sem_cadastro())]
    for p in pessoas:
        ocultas = models.get_deactivated_site_names()
        p["fazendas"] = [_dados_da_fazenda(a["site_name"], f"{p['user_id']}_{a['id']}") for a in p["areas"]
                         if a.get("site_name") and a["site_name"] not in ocultas]
    _completar_dados_fazendas(sem_cadastro + [fz for p in pessoas for fz in p["fazendas"]])
    for p in pessoas:
        p["faltando"] = _faltando_no_cadastro(p)
    _preencher_estacoes(sem_cadastro + [fz for p in pessoas for fz in p["fazendas"]])
    return pessoas, sem_cadastro


def _faltando_fazenda_completa(fz, ligados):
    """Gerenciar Fazendas (pedido do Alan, 23/11/2026): completa = municipio/estado, culturas e alguem
    ligado (cliente do app ou usuario). Grupo economico e' opcional."""
    falta = _faltando_na_fazenda(fz)
    if not fz.get("dono") and not ligados:
        falta.append("ligar a um cliente ou usuário")
    return falta


@app.route("/admin/solicitacoes")
@master_required
def admin_solicitacoes():
    """Gerenciar Fazendas (ex-"Gerenciar Clientes"; pedido do Alan, 23/11/2026): toda fazenda (da BioScout,
    do Mapas de Estudo e do app) num cartao com "Cadastro completo"/"Cadastro incompleto"; as pessoas
    (clientes e cadastros) foram pra aba Usuarios. Pedidos de contato continuam aqui."""
    pessoas, sem_cadastro = _pessoas_para_gerenciar()
    fazendas = []
    for p in pessoas:
        for fz in p["fazendas"]:
            fz["dono_nome"] = p.get("nome_completo") or p["username"]
            a = next((a for a in p["areas"] if a.get("site_name") == fz["site"]), None)
            fz["sinal"] = a.get("sinal") if a else None
            fazendas.append(fz)
    for fz in sem_cadastro:
        fz["dono_nome"] = ""
        fz["sinal"] = None
        fazendas.append(fz)
    for fz in fazendas:
        ligados = [] if fz.get("dono") else models.usuarios_ligados_a_fazenda(fz["site"])
        fz["faltando"] = _faltando_fazenda_completa(fz, ligados)
    fazendas.sort(key=lambda fz: _chave_alfabetica(fz["nome_exibicao"]))
    if request.args.get("exibir") in ("fazenda", "grupo"):
        session["gerenciar_fazendas_exibir"] = request.args["exibir"]
    exibir = session.get("gerenciar_fazendas_exibir", "fazenda")
    grupos, sem_grupo = {}, []
    for fz in fazendas:
        nome = (fz.get("grupo") or "").strip()
        if nome:
            grupos.setdefault(nome.lower(), {"nome": nome, "fazendas": []})["fazendas"].append(fz)
        else:
            sem_grupo.append(fz)
    return render_template("admin_solicitacoes.html", fazendas=fazendas, perfis=PERFIS_CADASTRO,
                           planos=models.get_planos(), hoje=_hoje_cuiaba().isoformat(),
                           sem_cadastro=sem_cadastro, exibir=exibir,
                           grupos=sorted(grupos.values(), key=lambda gr: _chave_alfabetica(gr["nome"])), sem_grupo=sem_grupo,
                           pedidos_contato=models.pedidos_contato(),
                           dados_desde_por_user=models.dados_desde_por_usuario())


@app.route("/admin/pedidos-contato/<int:pedido_id>/apagar", methods=["POST"])
@master_required
def admin_pedido_contato_apagar(pedido_id):
    models.apagar_pedido_contato(pedido_id)
    return _save_response("Pedido de contato apagado.", "admin_solicitacoes")


def _preencher_estacoes(fazendas):
    """Estacao do clima escolhida de cada fazenda, pra mostrar no cartao
    (pedido do Alan, 09/11/2026): `fz["estacao_txt"]`. Busca as estacoes
    proximas de todas de uma vez (`estacoes_mais_proximas_global_lote`)."""
    overrides = models.get_all_weather_station_overrides()
    com_coord = [fz for fz in fazendas if fz.get("lat") is not None]
    try:
        lote = countries.estacoes_mais_proximas_global_lote(
            [(fz["lat"], fz["lon"], fz["country_code"]) for fz in com_coord], n=3) if com_coord else []
    except Exception:
        lote = [[] for _ in com_coord]
    proximas = {fz["site"]: est for fz, est in zip(com_coord, lote)}
    for fz in fazendas:
        escolha = overrides.get(fz["site"])
        codigo = escolha["codigo"] if escolha else ""
        if not codigo:
            fz["estacao_txt"] = "📍 Clima na coordenada da própria fazenda"
        elif codigo == "__interp3__":
            fz["estacao_txt"] = "🔀 Média das 3 estações mais próximas"
        else:
            est = next((e for e in proximas.get(fz["site"], []) if e["codigo"] == codigo), None)
            fz["estacao_txt"] = (f"📡 {est['cidade']}/{est['uf']} ({codigo}) · {str(est['distancia_km']).replace('.', ',')} km"
                                 if est else f"📡 Estação {codigo}")


# Preenchimento automatico dos dados da fazenda (pedido do Alan, 10/11/2026):
# so' completa o que esta' VAZIO -- estado pelo fim do nome ("Dallas - MT"),
# culturas pelas safras de Manejos e municipio/estado pela coordenada
# (OpenStreetMap, em segundo plano, 1 por segundo). Nunca troca o digitado.
_UF_NO_NOME = re.compile(r"[-–/(]\s*([A-Za-z]{2})\s*\)?\s*$")
_GEO_LOCK = threading.Lock()
_GEO_TENTADOS = {}


def _gravar_dados_vazios(site, cidade="", uf="", culturas=""):
    ponto = _ponto_da_fazenda(site)
    atual = ponto or models.get_fazendas_dados().get(site) or {}
    cid0, uf0, cult0 = atual.get("cidade") or "", atual.get("uf") or "", atual.get("culturas") or ""
    cid1, uf1, cult1 = cid0 or cidade, uf0 or uf, cult0 or culturas
    if (cid1, uf1, cult1) == (cid0, uf0, cult0):
        return False
    area = atual.get("area_ha") or _soma_areas(cult1) or None
    if ponto:
        models.atualizar_dados_ponto(ponto["id"], cid1, uf1, cult1, area)
    else:
        models.salvar_fazenda_dados(site, cid1, uf1, cult1, area)
    return True


def _municipio_da_coordenada(lat, lon):
    import urllib.parse
    import urllib.request
    params = urllib.parse.urlencode({"format": "jsonv2", "lat": f"{float(lat):.5f}", "lon": f"{float(lon):.5f}",
                                     "zoom": 10, "accept-language": "pt-BR"})
    req = urllib.request.Request(f"https://nominatim.openstreetmap.org/reverse?{params}",
                                 headers={"User-Agent": "OneAgroMonitor/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            end = (json.load(resp) or {}).get("address") or {}
    except Exception:
        return "", ""
    cidade = next((end[k] for k in ("city", "town", "village", "municipality", "county") if end.get(k)), "")
    iso = end.get("ISO3166-2-lvl4") or ""
    return cidade[:80], (iso[3:] if iso.startswith("BR-") else "")


def _geocodificar_em_segundo_plano(pendentes):
    if app.config.get("TESTING") or not pendentes:
        return
    agora = time.time()
    pendentes = [p for p in pendentes if agora - _GEO_TENTADOS.get(p[0], 0) > 6 * 3600]
    if not pendentes or not _GEO_LOCK.acquire(blocking=False):
        return
    for p in pendentes:
        _GEO_TENTADOS[p[0]] = agora

    def rodar():
        try:
            with app.app_context():
                for site, lat, lon, pais in pendentes:
                    cidade, uf = _municipio_da_coordenada(lat, lon)
                    if cidade:
                        _gravar_dados_vazios(site, cidade, uf if pais == "BR" and uf in UFS_BR else "")
                    time.sleep(1.1)
        except Exception:
            app.logger.exception("Falha ao buscar o municipio das fazendas")
        finally:
            _GEO_LOCK.release()
    threading.Thread(target=rodar, daemon=True).start()


def _completar_dados_fazendas(fazendas):
    safras = models.get_all_farm_culturas()
    pendentes = []
    for fz in fazendas:
        culturas = ""
        if not fz["culturas"]:
            nomes = []
            for s, _rot in models.SAFRAS:
                c = (safras.get((fz["site"], s)) or {}).get("cultura")
                if c and c not in nomes:
                    nomes.append(c)
            culturas = ", ".join(nomes)
        uf = ""
        if not fz["uf"] and fz["country_code"] == "BR":
            for nome in (fz["nome_exibicao"], fz["site"]):
                m = _UF_NO_NOME.search(nome or "")
                if m and m.group(1).upper() in UFS_BR:
                    uf = m.group(1).upper()
                    break
        if (culturas or uf) and _gravar_dados_vazios(fz["site"], "", uf, culturas):
            fz["culturas"] = fz["culturas"] or culturas
            fz["uf"] = fz["uf"] or uf
            area = fz["area_ha"] or _soma_areas(fz["culturas"])
            fz["area_txt"] = f"{_fmt_ha(area)} ha" if area else "-"
        if not fz["cidade"] and fz["lat"] is not None:
            pendentes.append((fz["site"], fz["lat"], fz["lon"], fz["country_code"]))
    _geocodificar_em_segundo_plano(pendentes)


def _faltando_na_fazenda(fz):
    falta = []
    if not fz.get("cidade") or (not fz.get("uf") and fz.get("country_code", "BR") == "BR"):
        falta.append(f"município/estado de {fz['nome_exibicao']}")
    if not fz.get("culturas"):
        falta.append(f"culturas de {fz['nome_exibicao']}")
    elif not any(area and re.search(r"[1-9]", area) for _nome, area in _culturas_com_area(fz["culturas"])):
        # Cadastro completo so' com a area plantada de pelo menos uma cultura (pedido do Alan, 23/11/2026).
        falta.append(f"área plantada de pelo menos uma cultura de {fz['nome_exibicao']}")
    return falta


def _faltando_no_cadastro(p):
    """O que falta pro cadastro ficar completo (selo "Cadastro incompleto" e
    filtro em Gerenciar Clientes; pedido do Alan, 09/11/2026)."""
    falta = []
    if not (p.get("nome_completo") or "").strip():
        falta.append("nome completo")
    if not p.get("telefone"):
        falta.append("celular")
    if p.get("cliente"):
        if not p["cliente"].get("plano_id"):
            falta.append("plano")
        if not p.get("areas"):
            falta.append("fazenda")
        for fz in p.get("fazendas") or []:
            falta += _faltando_na_fazenda(fz)
    return falta


# Itens do menu Configuracoes (botao ⋮): (chave, rotulo, endpoint, quem ve
# -- chave de ABAS_CONFIG ou "master"). A ORDEM e' escolhida so' pelo Alan
# ("↕ Ordenar abas" no proprio menu; pedido do Alan, 01/11/2026), guardada
# no setting `ordem_menu_config` e vale pro menu de todo mundo (cada um so'
# ve os itens que pode abrir). Aba nova do menu entra aqui tambem.
MENU_CONFIG = [
    ("usuarios", "Usuários", "admin_users", "usuarios"),
    ("doencas", "Doenças e Culturas", "admin_doencas", "doencas"),
    ("fungicidas", "Manejo e Fungicidas", "admin_fungicidas", "fungicidas"),
    ("mapa", "Mapa", "mapa", "mapa"),
    ("mapa_interpolado", "Mapas de Estudo", "mapa_interpolado", "mapa_interpolado"),
    ("solo", "Mapas de Solo", "solo", "solo"),
    ("ndvi", "Mapas de NDVI", "ndvi", "ndvi"),
    ("envios", "Programação de Envios", "whatsapp_gerenciamento", "envios"),
    ("acessos", "Gerenciar Acessos", "admin_acessos", "master"),
    ("cadastros", "Gerenciar Fazendas", "admin_solicitacoes", "master"),
    ("planos", "Planos e Valores", "admin_planos", "master"),
    ("exportar", "Gerenciar Exportações", "admin_exportar", "master"),
    ("ocultas", "Gerenciar Fazendas Ocultas", "fazendas_ocultas", "master"),
    ("whatsapp", "Recuperação de senha", "admin_whatsapp", "master"),
    ("inteligencia", "Inteligência Fitossanitária", "inteligencia", "master"),
]
_ORDEM_MENU_KEY = "ordem_menu_config"


def _ordem_menu_config():
    try:
        salvo = json.loads(models.get_setting(_ORDEM_MENU_KEY) or "[]")
    except ValueError:
        salvo = []
    padrao = [m[0] for m in MENU_CONFIG]
    ordem = [c for c in salvo if c in padrao]
    # Item novo entre dois que ja' estao na ordem salva entra logo antes do que o segue no padrao (o Mapa antes de
    # Mapas de Estudo -- pedido do Alan, 04/12/2026); os outros que faltam vao pro fim, na ordem padrao.
    fim = []
    for i, chave in enumerate(padrao):
        if chave in ordem:
            continue
        antes, depois = (padrao[i - 1] if i else None), (padrao[i + 1] if i + 1 < len(padrao) else None)
        if antes in ordem and depois in ordem:
            ordem.insert(ordem.index(depois), chave)
        else:
            fim.append(chave)
    return ordem + fim


def _menu_config_do_usuario():
    por_chave = {m[0]: m for m in MENU_CONFIG}
    itens = []
    for chave in _ordem_menu_config():
        _c, rotulo, endpoint, quem = por_chave[chave]
        if current_user.is_master if quem == "master" else pode_acessar_aba(quem):
            itens.append({"chave": chave, "rotulo": rotulo, "endpoint": endpoint})
    return itens


@app.context_processor
def _inject_menu_config():
    if not current_user.is_authenticated or current_user.is_cliente:
        return {"menu_config": [], "pode_ordenar_menu": False}
    return {"menu_config": _menu_config_do_usuario(),
            "pode_ordenar_menu": current_user.username == ALAN_MAURO_USERNAME}


@app.route("/admin/menu-config/ordem", methods=["POST"])
@login_required
def salvar_ordem_menu_config():
    if current_user.username != ALAN_MAURO_USERNAME:
        abort(403)
    ordem = (request.get_json(silent=True) or {}).get("ordem") or []
    validas = {m[0] for m in MENU_CONFIG}
    if not isinstance(ordem, list) or not all(isinstance(c, str) and c in validas for c in ordem):
        abort(400)
    models.set_setting(_ORDEM_MENU_KEY, json.dumps(ordem))
    return jsonify({"ok": True, "ordem": _ordem_menu_config()})


@app.context_processor
def _inject_cadastros_novos():
    if current_user.is_authenticated and getattr(current_user, "is_master", False):
        return {"solicitacoes_pendentes": models.contar_cadastros_nao_vistos()}
    return {"solicitacoes_pendentes": 0}


# Linhas tiradas da tabela de planos (pedido do Alan, 07/11/2026): o plano
# continua com o valor que ja' tinha (campos escondidos no formulario).
RECURSOS_FORA_DA_TELA = {"fazenda_estimada", "esporos", "risco", "fungicidas", "regiao", "whatsapp_texto", "whatsapp_pdf"}


@app.route("/admin/planos")
@master_required
def admin_planos():
    return render_template(
        "admin_planos.html", planos=models.get_planos(), recursos=models.RECURSOS_PLANO,
        recursos_ocultos=RECURSOS_FORA_DA_TELA,
        ciclos=models.CICLOS_PLANO, moedas=models.MOEDAS, cotacao_dolar=cotacao.dolar(),
        tabela_preco=_tabela_precificacao(), moeda_tabela=_moeda_tabela(), max_faixas=MAX_FAIXAS,
        asaas_configurado=asaas.configurado(), asaas_webhook_ok=bool(asaas.token_webhook()),
        asaas_producao=os.environ.get("ASAAS_AMBIENTE", "").lower() == "producao",
        hoje=_hoje_cuiaba().isoformat(), estacoes_atendimento=_estacoes_atendimento(),
        atendimento=_atendimento_config(), ufs_br=UFS_BR,
        paises_atendimento=[(c, d["nome"]) for c, d in countries.COUNTRIES.items()],
    )


def _estacoes_atendimento():
    """Estacoes BioScout instaladas (fazendas reais com coordenada, sem as ocultas) pro "Mapa de
    atendimento por assinatura" de Planos e Valores (pedido do Alan, 13/11/2026), com o pais
    (marcado na fazenda ou pela coordenada)."""
    ocultas = models.get_deactivated_site_names()
    coords = data_reader.read_site_coordinates()
    paises = models.get_all_site_countries()
    lista = []
    for site, (lat, lon) in sorted(coords.items(), key=lambda kv: _ordem_fazenda(kv[0])):
        if site in ocultas or lat is None or lon is None:
            continue
        pais = paises.get(site)
        if not pais:
            try:
                pais = countries.detectar_pais_por_coordenada(lat, lon)
            except Exception:
                pais = countries.DEFAULT_COUNTRY
        lista.append({"site": site, "nome": _nome_exibicao(site), "lat": lat, "lon": lon, "pais": pais})
    return lista


_ATENDIMENTO_PAISES = "atendimento_paises"
_ATENDIMENTO_RAIO_UF = "atendimento_raio_uf"


def _atendimento_config():
    """Paises atendidos (None = todos) e raio de trabalho por estado do Brasil {UF: km} -- cartao do
    mapa de atendimento em Planos e Valores (pedido do Alan, 13/11/2026)."""
    try:
        paises = json.loads(models.get_setting(_ATENDIMENTO_PAISES) or "null")
    except ValueError:
        paises = None
    try:
        raio_uf = json.loads(models.get_setting(_ATENDIMENTO_RAIO_UF) or "{}")
    except ValueError:
        raio_uf = {}
    return {"paises": paises, "raio_uf": {uf: float(v) for uf, v in raio_uf.items() if uf in UFS_BR}}


def _raio_cliente(uf, plano):
    """Raio da fazenda estimada do cliente: o do estado (Planos e Valores > raio por estado) se o
    estado tiver; senao o do plano (pedido do Alan, 13/11/2026)."""
    raio_uf = _atendimento_config()["raio_uf"]
    uf = (uf or "").strip().upper()
    return raio_uf.get(uf) or (plano or {}).get("raio_km") or 50


def _aplicar_raio_estados(antes, depois):
    """Leva o raio por estado pras fazendas estimadas que ja' existem: estado com raio -> esse raio;
    estado que perdeu o raio -> volta pro raio do plano do cliente. Devolve quantas mudaram."""
    mudou = 0
    for f in models.fazendas_estimadas_de_clientes():
        uf = (f["uf"] or "").strip().upper()
        if uf in depois:
            novo = depois[uf]
        elif uf in antes:
            assinatura = models.get_assinatura(f["user_id"]) or {}
            plano = models.get_plano(assinatura["plano_id"]) if assinatura.get("plano_id") else None
            novo = (plano or {}).get("raio_km") or 50
        else:
            continue
        if abs((f["raio_km"] or 0) - novo) > 1e-9:
            models.set_virtual_farm_raio(f["site_name"], novo)
            mudou += 1
    return mudou


@app.route("/admin/planos/atendimento", methods=["POST"])
@master_required
def admin_planos_atendimento():
    paises = [p for p in request.form.getlist("pais_atendido") if p in countries.COUNTRIES]
    raio_uf = {}
    for uf in UFS_BR:
        if not request.form.get(f"uf_on__{uf}"):
            continue
        try:
            km = float((request.form.get(f"uf_raio__{uf}") or "").replace(",", "."))
        except ValueError:
            continue
        if 0 < km <= 2000:
            raio_uf[uf] = km
    antes = _atendimento_config()["raio_uf"]
    models.set_setting(_ATENDIMENTO_PAISES, json.dumps(paises))
    models.set_setting(_ATENDIMENTO_RAIO_UF, json.dumps(raio_uf))
    mudou = _aplicar_raio_estados(antes, raio_uf)
    return _save_response("Atendimento salvo." + (f" Raio atualizado em {mudou} fazenda(s) estimada(s)." if mudou else ""),
                          "admin_planos")


# Tabela de apoio pra precificar em dolar pela area monitorada (pedido do
# Alan, 07/11/2026): faixas FIXAS de area (ate' 100, 250, 500, 1.000,
# 2.000, 3.000, 5.000, 10.000 ha e acima de 10.000), o Master digita so' o
# U$/ha de cada faixa. A area do cadastro do cliente busca a faixa dela
# (valor intermediario cai na faixa de cima: 300 ha -> "ate' 500") e da'
# o preco e o raio (`preco_pela_area`, mostrado em Gerenciar Clientes).
# Setting `tabela_precificacao`; so' apoio -- nao muda plano nem cobranca.
_TABELA_PRECO_KEY = "tabela_precificacao"
# Moeda da tabela de apoio: U$ ou R$ (pedido do Alan, 09/11/2026). Os campos
# continuam "usd_ha"/"total_usd" por compatibilidade -- o valor esta' na moeda da tabela.
_TABELA_MOEDA_KEY = "tabela_precificacao_moeda"


# Preco fixo (pedido do Alan, 13/11/2026): marcado, o cliente paga a area do LIMITE da faixa
# (350 ha cai em "ate' 400" e paga 400 x valor/ha); a faixa "acima de" segue pela area.
_TABELA_FIXO_KEY = "tabela_preco_fixo"


def _preco_fixo():
    """Caixa unica antiga (13/11/2026) -- so' vale de padrao pra faixa gravada sem "fixo"."""
    return models.get_setting(_TABELA_FIXO_KEY) == "1"


def _fixo_por_faixa():
    """{ate_ha: True/False} -- "Preco fixo" por faixa (coluna da tabela, pedido do Alan,
    13/11/2026). Faixa sem a marca usa a caixa unica antiga; "acima de" nunca e' fixa."""
    try:
        salvo = json.loads(models.get_setting(_TABELA_PRECO_KEY) or "[]")
    except ValueError:
        salvo = []
    padrao = _preco_fixo()
    return {item["ate_ha"]: bool(item.get("fixo", padrao)) for item in salvo if isinstance(item, dict)
            and item.get("ate_ha") is not None} if isinstance(salvo, list) else {}


def _moeda_tabela():
    moeda = models.get_setting(_TABELA_MOEDA_KEY) or "USD"
    return moeda if moeda in models.MOEDAS else "USD"
FAIXAS_PRECO = [100, 250, 500, 1000, 2000, 3000, 5000, 10000, None]  # padrao; None = acima da ultima
MAX_FAIXAS = 20  # quantidade de faixas tambem editavel (pedido do Alan, 13/11/2026)


def _faixas_preco():
    """Limites das faixas da Tabela de apoio -- editaveis (pedido do Alan, 13/11/2026):
    os `ate_ha` gravados no setting, em ordem crescente, + None (acima da ultima).
    Sem nada gravado (ou gravado errado) = `FAIXAS_PRECO`."""
    try:
        salvo = json.loads(models.get_setting(_TABELA_PRECO_KEY) or "[]")
    except ValueError:
        salvo = []
    limites = [item.get("ate_ha") for item in salvo if isinstance(item, dict) and "ate_ha" in item] if isinstance(salvo, list) else []
    numeros = [a for a in limites if a is not None]
    if (2 <= len(limites) <= MAX_FAIXAS + 1 and limites[-1] is None and len(numeros) == len(limites) - 1
            and all(isinstance(a, (int, float)) and a > 0 for a in numeros)
            and all(a < b for a, b in zip(numeros, numeros[1:]))):
        return limites
    return list(FAIXAS_PRECO)


def _raio_km(area_ha):
    """Raio (km) do circulo com essa area: A = pi r^2 (1 ha = 0,01 km2)."""
    return math.sqrt(float(area_ha) * 0.01 / math.pi) if area_ha and area_ha > 0 else None


def _rotulo_faixa(ate_ha):
    if ate_ha is None:
        return f"acima de {_faixas_preco()[-2]:,} ha".replace(",", ".")
    return f"até {ate_ha:,} ha".replace(",", ".")


def _usd_ha_por_faixa():
    """{ate_ha (None = acima): U$/ha} do setting. Aceita o formato antigo
    (10 colunas de area livre): aproveita o valor das areas iguais a uma faixa."""
    try:
        salvo = json.loads(models.get_setting(_TABELA_PRECO_KEY) or "[]")
    except ValueError:
        salvo = []
    valores = {}
    for item in salvo if isinstance(salvo, list) else []:
        if not isinstance(item, dict) or item.get("usd_ha") is None:
            continue
        if "ate_ha" in item:
            valores[item["ate_ha"]] = item["usd_ha"]
        elif item.get("area_ha") in _faixas_preco():
            valores.setdefault(item["area_ha"], item["usd_ha"])
    return valores


def _tabela_precificacao():
    valores = _usd_ha_por_faixa()
    fixos = _fixo_por_faixa()
    padrao_fixo = _preco_fixo()
    faixas = []
    for ate in _faixas_preco():
        usd_ha = valores.get(ate)
        faixas.append({"ate_ha": ate, "rotulo": _rotulo_faixa(ate), "usd_ha": usd_ha,
                       "fixo": bool(ate) and fixos.get(ate, padrao_fixo),
                       "raio_km": _raio_km(ate) if ate else None,
                       "total_usd": ate * usd_ha if ate and usd_ha is not None else None})
    return faixas


def _faixa_da_area(area_ha):
    for ate in _faixas_preco():
        if ate is None or area_ha <= ate:
            return ate


def preco_pela_area(area_ha, cot=None):
    """Faixa da tabela de apoio pra essa area e o preco dela: {"area_ha",
    "faixa", "usd_ha", "total_usd", "total_brl", "raio_km"} (preco None se
    a faixa ainda nao tem U$/ha) ou None sem area."""
    try:
        area = float(area_ha)
    except (TypeError, ValueError):
        return None
    if area <= 0:
        return None
    ate = _faixa_da_area(area)
    usd_ha = _usd_ha_por_faixa().get(ate)
    fixo = ate is not None and _fixo_por_faixa().get(ate, _preco_fixo())
    area_cobrada = ate if fixo else area
    total = area_cobrada * usd_ha if usd_ha is not None else None
    moeda = _moeda_tabela()
    if moeda == "BRL":
        total_brl = total
    else:
        if cot is None:
            cot = cotacao.dolar()
        total_brl = total * cot["valor"] if total is not None and cot else None
    return {"area_ha": area, "faixa": _rotulo_faixa(ate), "usd_ha": usd_ha, "total_usd": total,
            "total_brl": total_brl, "raio_km": _raio_km(area), "moeda": moeda, "simbolo": models.MOEDAS[moeda],
            "preco_fixo": fixo, "area_cobrada": area_cobrada}


@app.route("/admin/planos/tabela", methods=["POST"])
@master_required
def admin_planos_tabela():
    def numero(texto):
        texto = (texto or "").strip().replace(",", ".")  # campos type=number: "1500", "0.35"
        if not texto:
            return None
        valor = float(texto)
        if valor < 0:
            raise ValueError
        return int(valor) if valor.is_integer() else valor
    faixas = []
    atuais = _faixas_preco()
    # Com os campos de area (13/11/2026) a quantidade de faixas vem do formulario:
    # ate_ha_0..n-1 + a linha "acima" (usd_ha_n). Sem eles, as faixas gravadas.
    n_area = len([k for k in request.form if re.fullmatch(r"ate_ha_\d+", k)])
    try:
        if n_area:
            if n_area > MAX_FAIXAS:
                raise ValueError
            limites_form = []
            for i in range(n_area):
                ate = numero(request.form.get(f"ate_ha_{i}"))
                if not ate:
                    raise ValueError
                limites_form.append(ate)
            atuais = limites_form + [None]
        fixos_antes = _fixo_por_faixa()
        por_linha = bool(request.form.get("tem_preco_fixo"))  # coluna "Preco fixo" (13/11/2026)
        for i, ate in enumerate(atuais):
            item = {"ate_ha": ate, "usd_ha": numero(request.form.get(f"usd_ha_{i}"))}
            if ate is not None:
                item["fixo"] = bool(request.form.get(f"fixo_{i}")) if por_linha else fixos_antes.get(ate, _preco_fixo())
            faixas.append(item)
    except ValueError:
        return _save_response("Tabela de apoio: área e valor por hectare precisam ser números maiores que zero.", "admin_planos", ok=False)
    # Sempre em ordem de area (pedido do Alan, 13/11/2026): ordena aqui; so' area repetida e' recusada.
    faixas = sorted((f for f in faixas if f["ate_ha"] is not None), key=lambda f: f["ate_ha"]) + \
        [f for f in faixas if f["ate_ha"] is None]
    limites = [f["ate_ha"] for f in faixas if f["ate_ha"] is not None]
    if any(a == b for a, b in zip(limites, limites[1:])):
        return _save_response("Tabela de apoio: duas faixas com a mesma área -- mude uma delas.", "admin_planos", ok=False)
    models.set_setting(_TABELA_PRECO_KEY, json.dumps(faixas))
    if request.form.get("moeda") in models.MOEDAS:
        models.set_setting(_TABELA_MOEDA_KEY, request.form["moeda"])
    if request.headers.get("X-Autosave") == "1":
        return {"ok": True, "message": "Tabela de apoio salva."}
    flash("Tabela de apoio salva.", "success")
    return redirect(url_for("admin_planos") + "#tabela-precificacao")


@app.route("/admin/planos/salvar", methods=["POST"])
@master_required
def admin_planos_salvar():
    """Salva TODOS os planos da tela de uma vez (um botao so'), mais o
    "Novo plano" se o nome dele foi preenchido. Confere tudo antes: com
    algum erro, nada e' gravado."""
    form = request.form
    chaves = [k for k in form.getlist("plano_ids") if k.isdigit()]
    # Salva sozinho (pedido do Alan, 12/11/2026): o "Novo plano" so' e'
    # criado quando tem nome E valor; criado, a tela recarrega.
    novo_incompleto = bool(form.get("nome__novo", "").strip()) and not form.get("valor__novo", "").strip()
    if form.get("nome__novo", "").strip() and not novo_incompleto:
        chaves.append("novo")
    planos = []
    for k in chaves:
        nome = form.get(f"nome__{k}", "").strip()
        try:
            valor = float(form.get(f"valor__{k}", "").replace(",", ".") or "x")
            max_pontos = int(form.get(f"max_pontos__{k}", "1"))
            raio_km = float(form.get(f"raio_km__{k}", "50").replace(",", "."))
            ordem = int(form.get(f"ordem__{k}", "0") or 0)
        except ValueError:
            return _save_response(f"Plano \"{nome or 'novo'}\": valor, lavouras, raio e ordem precisam ser números.",
                                  "admin_planos", ok=False)
        ciclo = form.get(f"ciclo__{k}")
        if not nome or valor < 0 or max_pontos < 1 or raio_km <= 0 or ciclo not in models.CICLOS_PLANO:
            return _save_response(f"Plano \"{nome or 'novo'}\": preencha nome, valor (0 = plano grátis), ciclo, lavouras e raio.",
                                  "admin_planos", ok=False)
        moeda = form.get(f"moeda__{k}", "BRL")
        if moeda not in models.MOEDAS:
            moeda = "BRL"
        planos.append((None if k == "novo" else int(k), nome, form.get(f"descricao__{k}", "").strip(), valor, ciclo,
                       max_pontos, raio_km, [r for r, _ in models.RECURSOS_PLANO if r in form.getlist(f"recursos__{k}")], bool(form.get(f"ativo__{k}")), ordem, moeda,
                       bool(form.get(f"preco_area__{k}"))))
    for dados in planos:
        models.salvar_plano(*dados)
    if request.headers.get("X-Autosave") == "1":
        if novo_incompleto:
            return {"ok": True, "message": "Planos salvos.", "aviso": "novo plano: digite o valor para criar"}
        return {"ok": True, "message": "Planos salvos.", "reload": "novo" in chaves}
    flash("Planos salvos.", "success")
    return redirect(url_for("admin_planos"))


@app.route("/admin/planos/<int:plano_id>/excluir", methods=["POST"])
@master_required
def admin_planos_excluir(plano_id):
    if models.excluir_plano(plano_id):
        flash("Plano excluído.", "success")
    else:
        flash("Esse plano tem assinantes -- desative-o em vez de excluir.", "error")
    return redirect(url_for("admin_planos"))


@app.route("/admin/clientes/<int:user_id>/cortesia", methods=["POST"])
@master_required
def admin_cliente_cortesia(user_id):
    """Libera (ou tira, data vazia) acesso sem cobranca ate' uma data --
    teste, parceiro, acerto fora do Asaas."""
    row = models.get_user_by_id(user_id)
    if not row or not row["is_cliente"]:
        abort(404)
    data = _parse_iso_date(request.form.get("cortesia_ate", ""))
    plano_id = request.form.get("plano_id", "")
    campos = {"cortesia_ate": data.isoformat() if data else None}
    if plano_id.isdigit() and models.get_plano(int(plano_id)):
        campos["plano_id"] = int(plano_id)
    models.atualizar_assinatura(user_id, **campos)
    return _save_response(f"Acesso de {row['username']} atualizado.", "admin_users")


# --- Fazendas no modelo unico (Gerenciar Clientes, pedido do Alan, 09/11/2026) ---
# Toda fazenda tem os mesmos dados: nome de exibicao, cadastro (cliente) e
# grupo dele, plano/validade do cadastro, municipio/estado, culturas e areas,
# coordenada, pais, estacao do clima e ativa/oculta. As do app ja' vem com
# isso; as da BioScout (e do Mapas de Estudo) o Master liga a um cadastro e
# completa aqui.

def _soma_areas(culturas_txt):
    return sum(_area_de_texto(a) for _c, a in _culturas_com_area(culturas_txt)) if culturas_txt else 0


def _origem_da_fazenda(site, ponto=None):
    if site not in models.virtual_farm_site_names():
        return "bioscout"
    return "estudo" if (not ponto or ponto.get("vinculada")) else "app"


def _ponto_da_fazenda(site):
    conn = models.get_db()
    row = conn.execute("SELECT * FROM cliente_pontos WHERE site_name = ? LIMIT 1", (site,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _dados_da_fazenda(site, idx="0", completo=False):
    """Dados de uma fazenda no modelo unico. `completo` = tambem as estacoes
    de clima proximas (so' no editor, carregado por fetch)."""
    ponto = _ponto_da_fazenda(site)
    livres = models.get_fazendas_dados().get(site) or {}
    fonte = ponto or livres
    coords = _coords_all().get(site)
    lat, lon = (ponto["lat"], ponto["lon"]) if ponto else (coords if coords else (None, None))
    pais = models.get_all_site_countries().get(site, countries.DEFAULT_COUNTRY)
    culturas = fonte.get("culturas") or ""
    area = fonte.get("area_ha") or _soma_areas(culturas)
    fz = {
        "site": site, "idx": idx, "nome_exibicao": _nome_exibicao(site), "ponto": ponto,
        "origem": _origem_da_fazenda(site, ponto), "dono": ponto["user_id"] if ponto else None,
        "cidade": fonte.get("cidade") or "", "uf": fonte.get("uf") or "", "culturas": culturas,
        "area_ha": area, "area_txt": f"{_fmt_ha(area)} ha" if area else "-",
        "lat": lat, "lon": lon, "country_code": pais,
        "ativo": site not in models.get_deactivated_site_names(), "plano": _plano_da_fazenda(site),
        "grupo": _grupo_economico_da_fazenda(site),
    }
    # Culturas no mesmo formato do app (tipo + caixa por cultura com a area + "Outra cultura").
    lista = _culturas_cliente()
    marcadas, areas, outra, area_outra, tipos = [], {}, "", "", set()
    for c, a in _culturas_com_area(culturas):
        valor = _fmt_ha(_area_de_texto(a)) if a and _area_de_texto(a) else ""
        if c in lista:
            marcadas.append(c)
            areas[c] = valor
            tipos.add(_grupo_da_cultura(c))
        else:
            outra, area_outra = c, valor
            tipos.add("hf")
    fz.update(lista_culturas=lista, marcadas=marcadas, areas=areas, outra=outra, area_outra=area_outra,
              tipos=[t for t in GRUPOS_CULTURA if t in tipos], grupos_cultura=GRUPOS_CULTURA,
              grupo_de={c: _grupo_da_cultura(c) for c in lista})
    if completo:
        escolha = models.get_all_weather_station_overrides().get(site)
        fz["estacoes_proximas"] = countries.estacoes_mais_proximas_global(lat, lon, pais, n=3) if lat is not None else []
        fz["estacao_selecionada"] = escolha["codigo"] if escolha else ""
        fz["estacao_pais"] = escolha["country_code"] if escolha else ""
    return fz


@app.route("/admin/fazendas/dados")
@master_required
def admin_fazenda_dados():
    site = request.args.get("site", "")
    if site not in (set(read_sites()) | models.virtual_farm_site_names()):
        abort(404)
    clientes = [{"id": c["id"], "nome": (models.get_cadastro_do_usuario(c["id"]) or {}).get("nome_completo") or c["username"]}
                for c in models.get_all_clientes()]
    # Usuarios da aba Usuarios tambem (pedido do Alan, 10/11/2026): ligar = liberar + receber o relatorio.
    usuarios = [{"id": u["id"], "nome": u["username"]} for u in models.get_all_users()]
    return render_template("_dados_fazenda.html", fz=_dados_da_fazenda(site, request.args.get("idx", "0"), completo=True),
                           countries=countries.COUNTRIES, ufs=UFS_BR, clientes_lista=clientes, usuarios_lista=usuarios,
                           usuarios_ligados=models.usuarios_ligados_a_fazenda(site))


@app.route("/admin/usuarios/<int:user_id>/ligar-fazenda", methods=["POST"])
@master_required
def admin_usuario_ligar_fazenda(user_id):
    """Ligar uma fazenda sem cadastro a um usuario da aba Usuarios: libera a
    fazenda e marca pra receber o relatorio (sem cadastro de cliente)."""
    row = models.get_user_by_id(user_id)
    site = request.form.get("site_name", "")
    if not row or row["is_cliente"] or site not in (set(read_sites()) | models.virtual_farm_site_names()):
        abort(404)
    models.liberar_fazenda_para_usuario(user_id, site)
    models.receber_relatorio_da_fazenda(user_id, site)
    flash(f"'{_nome_exibicao(site)}' liberada para {row['username']}, que passa a receber o relatório.", "success")
    return redirect(url_for("admin_solicitacoes"))


@app.route("/admin/usuarios/<int:user_id>/desligar-fazenda", methods=["POST"])
@master_required
def admin_usuario_desligar_fazenda(user_id):
    row = models.get_user_by_id(user_id)
    site = request.form.get("site_name", "")
    if not row or row["is_cliente"]:
        abort(404)
    models.desligar_fazenda_do_usuario(user_id, site)
    flash(f"'{_nome_exibicao(site)}' desligada de {row['username']}.", "success")
    return redirect(url_for("admin_solicitacoes"))


@app.route("/admin/fazendas/dados/salvar", methods=["POST"])
@master_required
def admin_fazenda_dados_salvar():
    """Municipio, estado e culturas/areas de qualquer fazenda (salva sozinho)."""
    site = request.form.get("site_name", "")
    if site not in (set(read_sites()) | models.virtual_farm_site_names()):
        abort(404)
    cidade = (request.form.get("cidade") or "").strip()[:80]
    uf = request.form.get("uf") if request.form.get("uf") in UFS_BR else ""
    # Mesmo formulario de culturas do app (tipo, culturas e area de cada uma).
    grupos = [gr for gr in GRUPOS_CULTURA if gr in request.form.getlist("grupo_cultura")]
    areas_grupo = _locais_do_form(request.form, _culturas_cliente(), grupos)[0]["areas_grupo"]
    culturas = ", ".join(f"{c} ({_fmt_ha(a)} ha)" for c, a, _g in areas_grupo if a > 0)
    area = sum(a for _c, a, _g in areas_grupo) or None
    ponto = _ponto_da_fazenda(site)
    if ponto:
        models.atualizar_dados_ponto(ponto["id"], cidade, uf, culturas, area,
                                     _area_preco_grupos(grupos, areas_grupo) if areas_grupo else None)
        _recalcular_cadastro(ponto["user_id"])
    else:
        models.salvar_fazenda_dados(site, cidade, uf, culturas, area)
    return _save_response("Dados da fazenda salvos.", "admin_solicitacoes")


def _fazendas_sem_cadastro():
    """Fazendas da BioScout e do Mapas de Estudo que ainda nao pertencem a
    nenhum cadastro (inclusive as ocultas), na ordem do site. Ponto "so'
    clima" fica so' no Mapas de Estudo (pedido do Alan, 09/11/2026)."""
    donos = models.donos_das_fazendas_clientes()
    so_clima = {vf["site_name"] for vf in models.get_all_virtual_farms() if vf.get("tipo") == "clima"}
    # Oculta vai pra Gerenciar Fazendas Ocultas e some daqui (pedido do Alan, 09/11/2026).
    todas = (set(read_sites()) | models.virtual_farm_site_names()) - so_clima - models.get_deactivated_site_names()
    return sorted((s for s in todas if s not in donos), key=_ordem_fazenda)


@app.route("/admin/fazendas/grupo/salvar", methods=["POST"])
@master_required
def admin_fazenda_grupo_salvar():
    """Grupo economico no editor da fazenda: na fazenda com cadastro muda o
    grupo do cadastro (vale pra todas as fazendas dele); sem cadastro, fica
    na propria fazenda (pedido do Alan, 09/11/2026)."""
    site = request.form.get("site_name", "")
    if site not in (set(read_sites()) | models.virtual_farm_site_names()):
        abort(404)
    grupo = (request.form.get("grupo_economico") or "").strip()[:40] or None
    ponto = _ponto_da_fazenda(site)
    if ponto:
        models.atualizar_dados_cadastro(ponto["user_id"], grupo_economico=grupo)
    else:
        models.salvar_grupo_fazenda_dados(site, grupo)
    return _save_response("Grupo salvo.", "admin_solicitacoes")


@app.route("/admin/clientes/novo", methods=["POST"])
@master_required
def admin_cliente_novo():
    """Cadastro feito pelo Master (ex.: fazendas da BioScout, que nao tem
    grupo): cria a conta de cliente (com login), o registro do cadastro, o
    plano/cortesia e liga as fazendas escolhidas."""
    f = request.form
    voltar = redirect(url_for("admin_users"))
    nome = (f.get("nome_completo") or "").strip()[:80]
    usuario = (f.get("username") or "").strip()[:60]
    senha = f.get("password") or ""
    telefone = _telefone_from_form(f) if (f.get("numero_telefone") or "").strip() else ""
    email = (f.get("email") or "").strip()[:120]
    grupo = (f.get("grupo_economico") or "").strip()[:40]
    erro = None
    if not nome or not usuario:
        erro = "Informe o nome e o usuário."
    elif models.username_em_uso(usuario):
        erro = f"O usuário '{usuario}' já existe."
    elif len(senha) < 6:
        erro = "A senha precisa ter pelo menos 6 caracteres."
    elif telefone and not _is_valid_phone(telefone):
        erro = "Celular inválido -- DDD + número."
    elif models.conta_com_contato(telefone, email):
        erro = "Esse celular ou e-mail já é de outra conta."
    if erro:
        flash(erro, "error")
        return voltar
    plano_id = f.get("plano_id", type=int)
    plano = models.get_plano(plano_id) if plano_id else None
    uid = models.criar_cliente(usuario, senha, email, telefone, "", plano["id"] if plano else None)
    models.registrar_cadastro({"username": usuario, "nome_completo": nome, "email": email, "telefone": telefone,
                               "tipo": "cliente", "user_id": uid, "grupo_economico": grupo or None})
    cortesia = _parse_iso_date(f.get("cortesia_ate", ""))
    if cortesia:
        models.atualizar_assinatura(uid, cortesia_ate=cortesia.isoformat(), status="ativa")
    livres = set(_fazendas_sem_cadastro())
    ligadas = [s for s in f.getlist("site") if s in livres]
    for s in ligadas:
        _vincular(uid, s)
    if set(ligadas) & set(read_sites()):
        # Cliente com fazenda da BioScout ve todo o historico; a data do cadastro so' vale pra quem
        # tem so' fazenda que nao vem da BioScout (pedido do Alan, 23/11/2026).
        models.set_user_dados_desde(uid, None)
    _recalcular_cadastro(uid)
    flash(f"Cliente '{nome}' criado com {len(ligadas)} fazenda(s).", "success")
    return voltar


def _vincular(user_id, site):
    lat, lon = _coords_all().get(site) or (0.0, 0.0)
    return models.vincular_fazenda(user_id, site, _nome_exibicao(site), lat, lon)


@app.route("/admin/clientes/<int:user_id>/vincular", methods=["POST"])
@master_required
def admin_cliente_vincular(user_id):
    row = models.get_user_by_id(user_id)
    site = request.form.get("site_name", "")
    if not row or not row["is_cliente"] or site not in set(_fazendas_sem_cadastro()):
        abort(404)
    _vincular(user_id, site)
    _recalcular_cadastro(user_id)
    flash(f"'{_nome_exibicao(site)}' ligada ao cadastro de {row['username']}.", "success")
    return redirect(_caminho_interno(request.referrer) or url_for("admin_solicitacoes"))


@app.route("/admin/clientes/<int:user_id>/desvincular/<int:ponto_id>", methods=["POST"])
@master_required
def admin_cliente_desvincular(user_id, ponto_id):
    site = models.desvincular_fazenda(user_id, ponto_id)
    if not site:
        abort(404)
    _recalcular_cadastro(user_id)
    flash(f"'{_nome_exibicao(site)}' saiu do cadastro (a fazenda continua no site).", "success")
    return redirect(_caminho_interno(request.referrer) or url_for("admin_solicitacoes"))


@app.route("/admin/clientes/<int:user_id>/grupo", methods=["POST"])
@master_required
def admin_cliente_grupo(user_id):
    """Grupo economico do cadastro (agrupa as fazendas dele em Recomendacoes)."""
    row = models.get_user_by_id(user_id)
    if not row:
        abort(404)
    grupo = (request.form.get("grupo_economico") or "").strip()[:40]
    if not models.get_cadastro_do_usuario(user_id):
        models.registrar_cadastro({"username": row["username"], "tipo": "cliente" if row["is_cliente"] else "fazenda",
                                   "user_id": user_id, "email": row["email"], "telefone": row["telefone"]})
    models.atualizar_dados_cadastro(user_id, grupo_economico=grupo or None)
    return _save_response("Grupo salvo.", "admin_users")


@app.route("/admin/clientes/<int:user_id>/excluir", methods=["POST"])
@master_required
def admin_cliente_excluir(user_id):
    row = models.get_user_by_id(user_id)
    if not row or not row["is_cliente"]:
        abort(404)
    erro = _excluir_cliente(user_id)
    if erro:
        flash(f"Não foi possível cancelar a cobrança no Asaas ({erro}) -- nada foi excluído.", "error")
    else:
        flash(f"Cliente {row['username']} excluído.", "success")
    return redirect(url_for("admin_users"))


def _bootstrap_once():
    """Cria as tabelas do banco e inicia o agendador de WhatsApp em
    background. Roda tanto no modo dev (`python app.py`) quanto sob um
    servidor WSGI de producao (gunicorn) -- nesse ultimo caso o bloco
    `__main__` abaixo nunca executa, entao o import do modulo e' o unico
    lugar pra inicializar. IMPORTANTE: gunicorn precisa rodar com 1
    worker so (`-w 1`, ver Procfile) -- com mais de um processo, cada um
    teria seu proprio agendador e mandaria cada relatorio agendado em
    duplicidade."""
    models.init_db()
    _sincronizar_apelidos()
    _bootstrap_admin_from_env()
    _bootstrap_master_qap()
    _criar_fazendas_das_lavouras_antigas()
    threading.Thread(target=_whatsapp_scheduler_loop, daemon=True).start()


def _bootstrap_master_qap():
    """QAP sem nenhum Master (banco recem-criado ou vazio): cria o
    "Alan Mauro" com a senha padrao (`models.DEFAULT_PASSWORD`), pra ele
    conseguir entrar e restaurar o backup da producao (pedido do Alan,
    31/10/2026). Nunca roda fora do QAP nem mexe em senha de quem ja existe."""
    if not AMBIENTE_QAP or models.existe_master() or models.get_user_by_username(models.MASTER_PRINCIPAL):
        return
    models.create_user(models.MASTER_PRINCIPAL, models.DEFAULT_PASSWORD, is_master=True)


def _bootstrap_admin_from_env():
    """Cria o primeiro usuario administrador a partir de
    `ADMIN_BOOTSTRAP_USERNAME`/`ADMIN_BOOTSTRAP_PASSWORD` (variaveis de
    ambiente), se as duas estiverem definidas e esse usuario ainda nao
    existir -- alternativa ao `setup_admin.py` (que pede senha
    interativamente) pra hospedagem onde nao da pra abrir um terminal
    dentro do container. So roda uma vez (usuario ja existente e'
    ignorado); nao apaga nem sobrescreve senha de ninguem."""
    username = os.environ.get("ADMIN_BOOTSTRAP_USERNAME")
    password = os.environ.get("ADMIN_BOOTSTRAP_PASSWORD")
    if not username or not password:
        return
    if models.get_user_by_username(username):
        return
    models.create_user(username, password, is_admin=True)


if __name__ == "__main__":
    models.init_db()
    _bootstrap_admin_from_env()
    _bootstrap_master_qap()
    _criar_fazendas_das_lavouras_antigas()
    # so inicia o agendador uma vez (o reloader do Flask sobe o processo 2x em modo debug)
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not app.debug:
        threading.Thread(target=_whatsapp_scheduler_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, debug=True)
else:
    _bootstrap_once()
