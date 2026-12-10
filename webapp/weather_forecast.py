"""Clima atual e previsao de chuva via Open-Meteo (https://open-meteo.com/) --
gratuito, sem necessidade de conta ou API key, usando a latitude/longitude de
cada estacao (ja vem no spore_counts.csv, uma por fazenda)."""
import json
import os
import threading
import time
import urllib.request
import urllib.parse
import estacoes_dados
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# Ultima falha de chamada a Open-Meteo (ou None depois de um sucesso) --
# mostrada no aviso do Painel so' pro admin (ver `app.dashboard`). Sem
# isso toda falha virava "sem clima" em silencio.
ultimo_erro = {"erro": None, "quando": None}


# Cota diaria gratuita da Open-Meteo (03/12/2026): 10.000 "chamadas" por dia; cada local conta 1, multiplicado por
# (variaveis / 10) e (dias / 14) quando passam disso, e por modelo. O site conta o que gasta (`uso_hoje`) e para as
# grades dos mapas em LIMITE_GRADES e todo o resto em LIMITE_TOTAL -- o mapa fica com o ultimo dado, mas os
# relatorios das fazendas nao ficam sem clima.
COTA_DIARIA = 10000
LIMITE_GRADES = 7000
LIMITE_TOTAL = 9500
# Clima historico da Inteligencia (base de arquivo, 10/12/2026): para quando o dia chega aqui, deixando o resto da
# cota pros relatorios e mapas.
LIMITE_ARQUIVO = 5000
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

def _uso():
    """Contagem do dia (guardada no arquivo, sobrevive a reinicio do site)."""
    uso = _carregar().setdefault("uso", {"dia": None, "chamadas": 0.0})
    if uso.get("dia") != _dia_cota():
        uso.update(dia=_dia_cota(), chamadas=0.0)
    return uso


class CotaEsgotada(Exception):
    pass


def _dia_cota():
    return datetime.now(timezone.utc).date().isoformat()  # a Open-Meteo zera a cota a' meia-noite UTC


def _peso_chamada(url):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    locais = len((q.get("latitude") or [""])[0].split(","))
    variaveis = sum(len(v[0].split(",")) for k, v in q.items() if k in ("hourly", "daily", "current"))
    if q.get("start_date") and q.get("end_date"):
        dias = (date.fromisoformat(q["end_date"][0]) - date.fromisoformat(q["start_date"][0])).days + 1
    else:
        dias = int((q.get("forecast_days") or ["7"])[0]) + int((q.get("past_days") or ["0"])[0])
    modelos = len((q.get("models") or [""])[0].split(",")) if q.get("models") else 1
    return locais * max(1.0, variaveis / 10) * max(1.0, dias / 14) * modelos


def uso_hoje():
    with _lock:
        return int(_uso()["chamadas"])


def _abrir_json(url, timeout):
    if url.startswith((OPEN_METEO_URL, ARCHIVE_URL)):
        peso = _peso_chamada(url)
        with _lock:
            uso = _uso()
            if url.startswith(ARCHIVE_URL) and uso["chamadas"] + peso > LIMITE_ARQUIVO:
                raise CotaEsgotada(f"limite diario do clima historico ({LIMITE_ARQUIVO} consultas da Open-Meteo)")
            if uso["chamadas"] + peso > LIMITE_TOTAL:
                raise CotaEsgotada(f"limite diario do site ({LIMITE_TOTAL} de {COTA_DIARIA} consultas da Open-Meteo)")
            uso["chamadas"] += peso
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.load(resp)
    except Exception as exc:
        ultimo_erro["erro"] = str(exc)[:200]
        ultimo_erro["quando"] = datetime.now().strftime("%d/%m %H:%M")
        raise
    ultimo_erro["erro"] = None
    ultimo_erro["quando"] = None
    return data


# ---------------------------------------------------------------------------
# Leituras CADENCIADAS (pedido do usuario, 15/10/2026 -- deixar o site mais
# leve): clima e previsao sao buscados so' as 04:45, 11:45 e 17:45 de Cuiaba
# (horarios trocados a pedido do usuario em 16/10/2026)
# (`HORARIOS_LEITURA`). Cada coordenada/estacao e' buscada no maximo 1x por
# "janela de leitura" (`janela_de_leitura`), numa chamada so' que ja traz
# historico horario dos ultimos 92 dias + previsao de 7 dias. Tudo fica
# gravado em disco (`STORE_PATH`, no mesmo volume persistente dos CSVs, entao
# sobrevive a deploy) e todas as telas leem dali -- clima "atual" sai da hora
# corrente da serie horaria ja guardada, sem chamada nova. A rodada roda no
# agendador (`app._whatsapp_scheduler_loop` -> `atualizar_todos`); coordenada
# que ainda nao foi buscada na janela (fazenda nova, estacao trocada) e'
# buscada sob demanda, uma vez, e entra no mesmo esquema.
# ---------------------------------------------------------------------------
DATA_DIR = Path(os.environ.get("BIOSCOUT_DATA_DIR", str(Path(__file__).parent.parent / "data")))
STORE_PATH = DATA_DIR / "open_meteo_diario.json"
HORARIOS_LEITURA = ((4, 45), (11, 45), (17, 45))  # (hora, minuto) de Cuiaba
DIAS_HISTORICO_GUARDADOS = 400
_HOURLY_CAMPOS = "temperature_2m,relative_humidity_2m,precipitation,wind_direction_10m"
_DAILY_CAMPOS = ("precipitation_sum,temperature_2m_max,temperature_2m_min,cloud_cover_mean,precipitation_probability_max,"
                 "wind_direction_10m_dominant,wind_speed_10m_max")
# Chuva prevista dos relatorios = media de 3 modelos globais (pedido do Alan, 13/11/2026): a media
# erra menos que um modelo so'. Sem resposta, fica o modelo padrao (best_match) da leitura normal.
MODELOS_CHUVA = ("ecmwf_ifs025", "gfs_seamless", "icon_seamless")

_lock = threading.RLock()
_store = None


def _agora_cuiaba():
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=4)


def janela_de_leitura(agora=None):
    """Identificador da leitura vigente ("YYYY-MM-DD HHh") -- o ultimo
    horario de `HORARIOS_LEITURA` que ja passou (antes das 04:45 ainda vale
    a das 17:45 do dia anterior). Muda 3x por dia; a cada mudanca o
    agendador busca tudo de novo."""
    agora = agora or _agora_cuiaba()
    passados = [(h, m) for h, m in HORARIOS_LEITURA if (h, m) <= (agora.hour, agora.minute)]
    if passados:
        return f"{agora.date().isoformat()} {passados[-1][0]:02d}h{passados[-1][1]:02d}"
    h, m = HORARIOS_LEITURA[-1]
    return f"{(agora - timedelta(days=1)).date().isoformat()} {h:02d}h{m:02d}"


def _carregar():
    global _store
    if _store is None:
        try:
            with open(STORE_PATH, encoding="utf-8") as f:
                _store = json.load(f)
        except (OSError, ValueError):
            _store = {}
        _store.setdefault("pontos", {})
        _store.pop("grades", None)  # formato antigo (uma grade por conjunto de pontos, 3x/dia) -- 03/12/2026
        _store.setdefault("grade_pontos", {})
        _store.setdefault("grade_meta", {})
        _store.setdefault("estacoes", {})
        _store.setdefault("previsoes", {})
        _store.setdefault("ultima_rodada", None)
    return _store


def _salvar():
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_store, f, separators=(",", ":"))
    os.replace(tmp, STORE_PATH)


def _chave(lat, lon):
    return f"{round(float(lat), 4)},{round(float(lon), 4)}"


def _falhou_ha_pouco(registro):
    """Ja falhou NESTA janela de leitura -- so' tenta de novo no proximo
    horario (04:45/11:45/17:45), pra' nao ficar repetindo a chamada
    (pedido do usuario: site mais leve). Enquanto isso valem o backup e a
    ultima leitura guardada."""
    return (registro or {}).get("falha_janela") == janela_de_leitura()


def _ponto(lat, lon, salvar=True):
    """Dados guardados da coordenada, buscando na Open-Meteo so' se ainda
    nao tem a leitura da janela (e nao falhou ha pouco). Em falha devolve o
    que ja tinha (leitura antiga ainda serve -- a previsao cobre 7 dias),
    ou None se nunca teve nada."""
    chave = _chave(lat, lon)
    dia = janela_de_leitura()
    precisa_extras = False
    with _lock:
        registro = _carregar()["pontos"].get(chave)
        # Leitura guardada antes da media de modelos/probabilidade (13/11/2026) nao tem
        # "chuva_modelos": busca de novo 1 vez, sem esperar a proxima janela.
        atual = registro and "chuva_modelos" in registro
        if registro and ((registro.get("dia") == dia and atual) or _falhou_ha_pouco(registro)):
            precisa_extras = (registro.get("horas") and not registro.get("extras_dia")
                              and registro.get("extras_janela") != dia
                              and not all((registro.get("daily") or {}).get(c) for c in _CAMPOS_EXTRAS_DIA))
            if not precisa_extras:
                return registro if registro.get("horas") else None
    if precisa_extras:
        # Leitura da janela sem probabilidade/vento do dia (MET Norway, falha ou formato antigo): busca so' esses
        # (busca leve, 1x por janela).
        extras = _extras_do_dia(lat, lon)
        with _lock:
            registro = dict(registro, extras_dia=extras or {}, extras_janela=dia)
            _store["pontos"][chave] = registro
            if salvar:
                _salvar()
        return registro
    params = {
        "latitude": lat, "longitude": lon,
        "hourly": _HOURLY_CAMPOS, "daily": _DAILY_CAMPOS,
        # 92 dias so' na 1a busca; depois o historico ja' esta' guardado e bastam 3 (cota diaria da Open-Meteo:
        # cada chamada com mais de 2 semanas de dados conta como varias -- 03/12/2026).
        "past_days": 3 if (registro or {}).get("horas") else 92, "forecast_days": 7, "timezone": "auto",
    }
    url = f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}"
    try:
        data = _abrir_json(url, timeout=30)
        hourly = data.get("hourly", {})
        colunas = [hourly.get(c) or [] for c in ("temperature_2m", "relative_humidity_2m", "precipitation", "wind_direction_10m")]
        novas = {
            t: [col[i] if i < len(col) else None for col in colunas]
            for i, t in enumerate(hourly.get("time", []))
        }
        daily, utc_offset, fonte = data.get("daily", {}), data.get("utc_offset_seconds", 0), "Open-Meteo"
    except Exception:
        try:
            utc_offset = (registro or {}).get("utc_offset")
            if utc_offset is None:
                utc_offset = _offset_estimado(lat, lon)
            novas, daily = _met_norway(lat, lon, utc_offset)
            fonte = "MET Norway"
        except Exception as exc:
            ultimo_erro["erro"] = f"{ultimo_erro.get('erro') or 'Open-Meteo falhou'}; backup MET Norway: {str(exc)[:120]}"
            ultimo_erro["quando"] = datetime.now().strftime("%d/%m %H:%M")
            with _lock:
                registro = dict(registro or {})
                registro["falha_janela"] = janela_de_leitura()
                _store["pontos"][chave] = registro
            return registro if registro.get("horas") else None

    chuva_modelos = (_chuva_media_modelos(lat, lon) if fonte == "Open-Meteo" else None) or (registro or {}).get("chuva_modelos")
    extras_dia = {}
    if not all(daily.get(c) for c in _CAMPOS_EXTRAS_DIA):
        extras_dia = _extras_do_dia(lat, lon) or (registro or {}).get("extras_dia") or {}
    corte = (datetime.now() - timedelta(days=DIAS_HISTORICO_GUARDADOS)).strftime("%Y-%m-%d")
    with _lock:
        horas = dict((registro or {}).get("horas") or {})
        horas.update(novas)
        horas = {t: v for t, v in horas.items() if t >= corte}
        registro = {"dia": dia, "horas": horas, "daily": daily, "utc_offset": utc_offset, "fonte": fonte,
                    "chuva_modelos": chuva_modelos, "extras_dia": extras_dia, "extras_janela": dia}
        _store["pontos"][chave] = registro
        if salvar:
            _salvar()
    return registro


_CAMPOS_EXTRAS_DIA = ("precipitation_probability_max", "wind_direction_10m_dominant", "wind_speed_10m_max")


def _extras_do_dia(lat, lon):
    """{campo: {"YYYY-MM-DD": valor}} da probabilidade de chuva e do vento do dia numa busca leve (so' daily, sem
    historico) -- a leitura principal pesada as vezes cai no MET Norway, que nao tem probabilidade, e o relatorio
    ficava sem ela (pedido do Alan, 16/11/2026). None em falha."""
    params = {"latitude": lat, "longitude": lon, "daily": ",".join(_CAMPOS_EXTRAS_DIA), "forecast_days": 7,
              "timezone": "auto"}
    try:
        daily = _abrir_json(f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}", timeout=30).get("daily", {})
    except Exception:
        return None
    saida = {c: {dia: v for dia, v in zip(daily.get("time", []), daily.get(c) or []) if v is not None}
             for c in _CAMPOS_EXTRAS_DIA}
    return saida if any(saida.values()) else None


def _chuva_media_modelos(lat, lon):
    """{"YYYY-MM-DD": mm} = media da chuva diaria prevista pelos modelos de
    `MODELOS_CHUVA` (so' os que responderam no dia), ou None em falha."""
    params = {
        "latitude": lat, "longitude": lon, "daily": "precipitation_sum",
        "models": ",".join(MODELOS_CHUVA), "forecast_days": 7, "timezone": "auto",
    }
    try:
        daily = _abrir_json(f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}", timeout=30).get("daily", {})
    except Exception:
        return None
    series = [daily.get(f"precipitation_sum_{m}") or [] for m in MODELOS_CHUVA]
    saida = {}
    for i, dia in enumerate(daily.get("time", [])):
        valores = [s[i] for s in series if i < len(s) and s[i] is not None]
        if valores:
            saida[dia] = round(sum(valores) / len(valores), 1)
    return saida or None


def _estacao(country_code, codigo, uf, salvar=True):
    """Leitura da janela das horas MEDIDAS pela estacao oficial (ver
    `estacoes_dados`) -- mesmo esquema de `_ponto`: no maximo 1 busca por
    janela de leitura, acumulando o historico em disco, backoff em falha.
    Primeira busca traz 90 dias; as seguintes, so' os ultimos 3 (o resto
    ja esta guardado). None se o pais nao tem integracao/credencial."""
    if not estacoes_dados.configurado(country_code):
        return None
    chave = f"{country_code}:{codigo}"
    dia = janela_de_leitura()
    with _lock:
        registro = _carregar()["estacoes"].get(chave)
        if registro and (registro.get("dia") == dia or _falhou_ha_pouco(registro)):
            return registro if registro.get("horas") else None
    hoje = _agora_cuiaba().date()
    inicio = hoje - timedelta(days=3 if (registro or {}).get("horas") else 90)
    try:
        novas, fonte = estacoes_dados.buscar_horas(country_code, codigo, uf, inicio.isoformat(), hoje.isoformat())
    except Exception as exc:
        ultimo_erro["erro"] = f"estacao {chave}: {str(exc)[:180]}"
        ultimo_erro["quando"] = datetime.now().strftime("%d/%m %H:%M")
        with _lock:
            registro = dict(registro or {})
            registro["falha_janela"] = janela_de_leitura()
            _store["estacoes"][chave] = registro
        return registro if registro.get("horas") else None
    corte = (datetime.now() - timedelta(days=DIAS_HISTORICO_GUARDADOS)).strftime("%Y-%m-%d")
    with _lock:
        horas = dict((registro or {}).get("horas") or {})
        horas.update(novas)
        horas = {t: v for t, v in horas.items() if t >= corte}
        registro = {"dia": dia, "horas": horas, "uf": uf, "fonte": fonte}
        _store["estacoes"][chave] = registro
        if salvar:
            _salvar()
    return registro


def fonte_estacao(country_code, codigo):
    """De onde veio a ultima leitura guardada da estacao ("INMET",
    "DMC", "SMN") -- None se ainda nao ha leitura."""
    with _lock:
        return (_carregar()["estacoes"].get(f"{country_code}:{codigo}") or {}).get("fonte")


def horas_estacao_por_dia(country_code, codigo, uf, data_inicio, data_fim):
    """Horas MEDIDAS pela estacao oficial entre as datas (inclusive),
    agrupadas por dia local -- mesmo formato de `get_historico_horario`.
    {} se nao houver integracao/dado."""
    registro = _estacao(country_code, codigo, uf)
    if not registro:
        return {}
    por_dia = {}
    for t in sorted(registro["horas"]):
        v = registro["horas"][t]
        if v[0] is None or not (data_inicio <= t[:10] <= data_fim):
            continue
        por_dia.setdefault(t[:10], []).append({"temp": v[0], "umidade": v[1], "chuva": v[2] or 0, "vento": v[3]})
    return por_dia


def previsao_estacao(country_code, codigo):
    """Previsao do orgao nacional pra' estacao (hoje so' o SMN da
    Argentina, ver `estacoes_dados.previsao_smn`): {"YYYY-MM-DDTHH:00":
    [temp, chuva_mm]} de 3 em 3 horas -- buscada 1x por janela de leitura,
    guardada em disco. {} se o pais nao publica previsao legivel."""
    if country_code != "AR":
        return {}
    chave = f"{country_code}:{codigo}"
    dia = janela_de_leitura()
    with _lock:
        registro = _carregar()["previsoes"].get(chave)
        if registro and (registro.get("dia") == dia or _falhou_ha_pouco(registro)):
            return registro.get("horas") or {}
    try:
        horas = estacoes_dados.previsao_smn(codigo)
    except Exception as exc:
        ultimo_erro["erro"] = f"previsao {chave}: {str(exc)[:180]}"
        ultimo_erro["quando"] = datetime.now().strftime("%d/%m %H:%M")
        with _lock:
            registro = dict(registro or {})
            registro["falha_janela"] = janela_de_leitura()
            _store["previsoes"][chave] = registro
        return registro.get("horas") or {}
    with _lock:
        _store["previsoes"][chave] = {"dia": dia, "horas": horas}
        _salvar()
    return horas


def ultimas_24h_estacao(country_code, codigo, uf):
    """Ultimas 24 horas medidas pela estacao (lista de {"hora", "temp",
    "umidade", "chuva"}, mais antiga primeiro) -- [] se nao houver."""
    registro = _estacao(country_code, codigo, uf)
    if not registro:
        return []
    ultimas = sorted(t for t, v in registro["horas"].items() if v[0] is not None)[-24:]
    return [_hora_dict(t, registro["horas"][t]) for t in ultimas]


MET_NORWAY_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
# A MET Norway exige identificar o aplicativo no User-Agent (termos de uso);
# dados sob CC BY 4.0 -- a fonte aparece como "MET Norway" no rotulo.
MET_NORWAY_USER_AGENT = "OneAgroMonitor/1.0 (+https://oneagroapp.com.br)"


def _offset_estimado(lat, lon):
    """Fuso (segundos) quando ainda nao ha leitura da Open-Meteo pra'
    coordenada: Chile pela mesma regra de verao/inverno usada no resto do
    site; resto da America do Sul pela longitude (UTC-3 a UTC-5)."""
    if lon < -66.5 and lat < -17:
        horas = -3 if datetime.now().month in (9, 10, 11, 12, 1, 2, 3, 4) else -4
    else:
        horas = max(-5, min(-3, round(lon / 15)))
    return horas * 3600


def _met_norway(lat, lon, utc_offset):
    """Backup da previsao quando a Open-Meteo falha (pedido do usuario,
    15/10/2026): Locationforecast 2.0 da MET Norway (gratuita, sem
    chave), mesmo formato de `_ponto` -- ({"YYYY-MM-DDTHH:00" local:
    [temp, umidade, chuva, vento]}, daily no formato da Open-Meteo).
    Hora a hora nos primeiros ~2-3 dias, depois de 6 em 6 h (cada ponto
    de 6 h vira 6 horas iguais, chuva dividida entre elas). So' previsao
    -- nao traz historico."""
    params = urllib.parse.urlencode({"lat": round(float(lat), 4), "lon": round(float(lon), 4)})
    req = urllib.request.Request(f"{MET_NORWAY_URL}?{params}", headers={"User-Agent": MET_NORWAY_USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    serie = (data.get("properties") or {}).get("timeseries") or []
    if not serie:
        raise RuntimeError("resposta sem previsao")
    offset = timedelta(seconds=utc_offset)
    horas, nuvens_por_dia = {}, {}
    for i, ponto in enumerate(serie):
        dt_utc = datetime.fromisoformat(ponto["time"].replace("Z", "+00:00")).replace(tzinfo=None)
        dados = ponto.get("data") or {}
        instante = (dados.get("instant") or {}).get("details") or {}
        if "next_1_hours" in dados:
            passo, chuva = 1, ((dados["next_1_hours"].get("details") or {}).get("precipitation_amount"))
        else:
            passo = 6 if "next_6_hours" in dados else 1
            chuva = ((dados.get("next_6_hours") or {}).get("details") or {}).get("precipitation_amount")
        for h in range(passo):
            local = dt_utc + offset + timedelta(hours=h)
            horas[local.strftime("%Y-%m-%dT%H:00")] = [
                instante.get("air_temperature"), instante.get("relative_humidity"),
                round(chuva / passo, 2) if chuva is not None else None, instante.get("wind_from_direction"),
            ]
        if instante.get("cloud_area_fraction") is not None:
            nuvens_por_dia.setdefault((dt_utc + offset).date().isoformat(), []).append(instante["cloud_area_fraction"])
    por_dia = {}
    for t, v in horas.items():
        por_dia.setdefault(t[:10], []).append(v)
    dias = sorted(por_dia)
    daily = {
        "time": dias,
        "precipitation_sum": [round(sum(v[2] or 0 for v in por_dia[d]), 1) for d in dias],
        "temperature_2m_max": [max(v[0] for v in por_dia[d] if v[0] is not None) for d in dias],
        "temperature_2m_min": [min(v[0] for v in por_dia[d] if v[0] is not None) for d in dias],
        "cloud_cover_mean": [round(sum(nuvens_por_dia[d]) / len(nuvens_por_dia[d])) if nuvens_por_dia.get(d) else None for d in dias],
    }
    return horas, daily


def _hora_atual_local(registro):
    agora = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=registro.get("utc_offset", 0))
    return agora.strftime("%Y-%m-%dT%H:00")


def _hora_dict(t, v):
    return {"hora": t, "temp": v[0], "umidade": v[1], "chuva": v[2]}


def rodada_pendente():
    with _lock:
        return _carregar()["ultima_rodada"] != janela_de_leitura()


def atualizar_todos(coordenadas, estacoes=()):
    """Rodada das 04:45/11:45/17:45: busca a leitura da janela de cada
    (lat, lon) e estacao, gravando o arquivo uma vez so' no fim. O que
    falhar fica pra' proxima janela (`_falhou_ha_pouco`) -- a rodada conta
    como feita e o agendador nao repete as chamadas ate' o proximo
    horario."""
    vistas = set()
    for lat, lon in coordenadas:
        chave = _chave(lat, lon)
        if chave in vistas:
            continue
        vistas.add(chave)
        _ponto(lat, lon, salvar=False)
    for country_code, codigo, uf in estacoes:
        if not estacoes_dados.configurado(country_code) or f"{country_code}:{codigo}" in vistas:
            continue
        vistas.add(f"{country_code}:{codigo}")
        _estacao(country_code, codigo, uf, salvar=False)
        previsao_estacao(country_code, codigo)
    # Pontos das grades de chuva/nuvens dos mapas pedidos nos ultimos 3 dias -- 1x por dia (03/12/2026).
    for tipo in list(TIPOS_GRADE):
        _atualizar_pontos_da_grade(tipo, salvar=False)
    with _lock:
        _store["ultima_rodada"] = janela_de_leitura()
        _salvar()


def get_weather_forecast(lat, lon):
    """Retorna dict com clima atual, previsao dos proximos 5 dias e o
    historico horario das ultimas 24h (temperatura/umidade/chuva -- usado
    pra calibrar o risco de germinacao com base no que realmente aconteceu,
    nao so' a leitura do instante -- ver `app._calc_risco_germinacao`), ou
    None se nao houver dado. Sai da leitura diaria guardada (`_ponto`);
    "atual" e' a hora corrente da serie horaria."""
    registro = _ponto(lat, lon)
    if not registro:
        return None
    horas = registro["horas"]
    hora_atual = _hora_atual_local(registro)
    hoje = hora_atual[:10]
    ordenadas = sorted(horas)
    passadas = [t for t in ordenadas if t <= hora_atual and horas[t][0] is not None]
    futuras = [t for t in ordenadas if t > hora_atual]
    atual = horas[passadas[-1]] if passadas else [None, None, None, None]

    daily = registro.get("daily", {})
    dias = daily.get("time", [])
    chuva = daily.get("precipitation_sum", [])
    tmax = daily.get("temperature_2m_max", [])
    tmin = daily.get("temperature_2m_min", [])
    nuvens = daily.get("cloud_cover_mean", [])
    probabilidade = daily.get("precipitation_probability_max", [])
    vento_dir = daily.get("wind_direction_10m_dominant", [])
    vento_kmh = daily.get("wind_speed_10m_max", [])
    extras = registro.get("extras_dia") or {}

    def _do_dia(lista, campo, i):
        valor = lista[i] if i < len(lista) else None
        return valor if valor is not None else (extras.get(campo) or {}).get(dias[i])
    media_modelos = registro.get("chuva_modelos") or {}
    previsao = []
    chuva_hoje_mm = chuva_hoje_prob = None
    for i in range(len(dias)):
        if dias[i] == hoje:
            # Chuva prevista pro dia de hoje (pedido do Alan, 13/11/2026: substitui "Chuva agora").
            chuva_hoje_mm = media_modelos.get(hoje, chuva[i] if i < len(chuva) else None)
            chuva_hoje_prob = _do_dia(probabilidade, "precipitation_probability_max", i)
        if dias[i] <= hoje:
            continue
        previsao.append({
            "data": dias[i],
            "chuva_mm": media_modelos.get(dias[i], chuva[i] if i < len(chuva) else None),
            "chuva_prob": _do_dia(probabilidade, "precipitation_probability_max", i),
            "temp_max": tmax[i] if i < len(tmax) else None,
            "temp_min": tmin[i] if i < len(tmin) else None,
            "nuvens_pct": nuvens[i] if i < len(nuvens) else None,
            # Vento do dia (sequencia de aplicacao no PDF, pedido do Alan, 16/11/2026).
            "vento_dir": _do_dia(vento_dir, "wind_direction_10m_dominant", i),
            "vento_kmh": _do_dia(vento_kmh, "wind_speed_10m_max", i),
        })

    # Previsao horaria por dia -- usada pro risco de germinacao previsto
    # dos proximos dias (`app.calc_risco_diario_pct`).
    futuras_por_dia = {}
    for t in futuras:
        futuras_por_dia.setdefault(t[:10], []).append(_hora_dict(t, horas[t]))

    ultimas_24h = [_hora_dict(t, horas[t]) for t in passadas[-24:]]
    # Soma da chuva de cada uma das ultimas 24h (cada ponto horario ja e' o
    # total precipitado NAQUELA hora) -- acumulado real do dia todo.
    chuva_24h_mm = round(sum(p["chuva"] for p in ultimas_24h if p.get("chuva") is not None), 1) if ultimas_24h else None

    return {
        "temperatura_atual": atual[0],
        "umidade_atual": atual[1],
        "chuva_atual_mm": atual[2],
        "chuva_hoje_mm": chuva_hoje_mm,
        "chuva_hoje_prob": chuva_hoje_prob,
        "chuva_24h_mm": chuva_24h_mm,
        "previsao_5_dias": previsao[:5],
        "ultimas_24h": ultimas_24h,
        "previsao_horaria_por_dia": futuras_por_dia,
        "fonte_previsao": registro.get("fonte", "Open-Meteo"),
    }


def _media(valores):
    valores = [v for v in valores if v is not None]
    return round(sum(valores) / len(valores), 1) if valores else None


def _media_por_horario(listas_de_pontos, campos):
    """`listas_de_pontos` = uma lista de listas (uma por estacao), cada
    uma com pontos horarios {"hora":, campo1:, campo2:, ...}. Casa por
    `"hora"` (nao por indice -- uma estacao pode ter um ponto a mais/
    menos que outra, ex. uma chamada que demorou um pouco mais e pegou
    uma hora nova) e devolve uma lista so', ordenada, com cada campo
    sendo a media das estacoes que tinham aquele horario."""
    por_hora = {}
    for pontos in listas_de_pontos:
        for p in pontos:
            por_hora.setdefault(p["hora"], []).append(p)
    saida = []
    for hora in sorted(por_hora):
        pontos = por_hora[hora]
        item = {"hora": hora}
        for campo in campos:
            item[campo] = _media([p.get(campo) for p in pontos])
        saida.append(item)
    return saida


def get_weather_forecast_interpolado(coords_list):
    """Chama `get_weather_forecast` pra cada (lat, lon) de `coords_list`
    (as 3 estacoes oficiais mais proximas de uma fazenda, ver
    `app._weather_coords_all`/aba Fazendas > "Interpolacao das 3
    estacoes mais proximas") e MEDIA os campos correspondentes -- uma
    estacao que falhar (rede, coordenada invalida etc.) e' simplesmente
    ignorada, a media sai so' das que responderam; None se NENHUMA
    responder. Mesmo formato de retorno de `get_weather_forecast`, pra
    quem chama (`app._get_weather_for_site`) nao precisar saber a
    diferenca."""
    resultados = [get_weather_forecast(lat, lon) for lat, lon in coords_list]
    resultados = [r for r in resultados if r]
    if not resultados:
        return None

    previsao_5_dias = []
    n_dias = min(len(r["previsao_5_dias"]) for r in resultados)
    for i in range(n_dias):
        dias_i = [r["previsao_5_dias"][i] for r in resultados]
        previsao_5_dias.append({
            "data": dias_i[0]["data"],
            "chuva_mm": _media([d["chuva_mm"] for d in dias_i]),
            "chuva_prob": _media([d.get("chuva_prob") for d in dias_i]),
            "temp_max": _media([d["temp_max"] for d in dias_i]),
            "temp_min": _media([d["temp_min"] for d in dias_i]),
            "nuvens_pct": _media([d["nuvens_pct"] for d in dias_i]),
            "vento_dir": dias_i[0].get("vento_dir"),
            "vento_kmh": _media([d.get("vento_kmh") for d in dias_i]),
        })

    ultimas_24h = _media_por_horario([r["ultimas_24h"] for r in resultados], ["temp", "umidade", "chuva"])

    todas_datas = set()
    for r in resultados:
        todas_datas.update(r["previsao_horaria_por_dia"].keys())
    previsao_horaria_por_dia = {
        data: _media_por_horario(
            [r["previsao_horaria_por_dia"].get(data, []) for r in resultados], ["temp", "umidade", "chuva"]
        )
        for data in todas_datas
    }

    return {
        "temperatura_atual": _media([r["temperatura_atual"] for r in resultados]),
        "umidade_atual": _media([r["umidade_atual"] for r in resultados]),
        "chuva_atual_mm": _media([r["chuva_atual_mm"] for r in resultados]),
        "chuva_hoje_mm": _media([r.get("chuva_hoje_mm") for r in resultados]),
        "chuva_hoje_prob": _media([r.get("chuva_hoje_prob") for r in resultados]),
        "chuva_24h_mm": _media([r["chuva_24h_mm"] for r in resultados]),
        "previsao_5_dias": previsao_5_dias,
        "ultimas_24h": ultimas_24h,
        "previsao_horaria_por_dia": previsao_horaria_por_dia,
    }


# Limite da Open-Meteo gratuita: 600 chamadas/minuto, e cada ponto de uma
# grade em lote conta como uma chamada -- grade maior que isso vai em lotes,
# esperando a janela de 1 minuto liberar entre um e outro.
GRADE_LOTE_PONTOS = 500
DIAS_GRADE = 6  # dias mostrados nas camadas de chuva/nuvens (hoje + 5)
_GRADE_LIMITE_MINUTO = 550
_grade_envios = []  # [(timestamp, pontos)] dos ultimos 60s
_grade_envios_lock = threading.Lock()
_grade_busca_locks = {}


def _aguardar_cota_minuto(pontos):
    while True:
        with _grade_envios_lock:
            agora = time.monotonic()
            _grade_envios[:] = [(t, n) for t, n in _grade_envios if agora - t < 60]
            usados = sum(n for _, n in _grade_envios)
            if not _grade_envios or usados + pontos <= _GRADE_LIMITE_MINUTO:
                _grade_envios.append((agora, pontos))
                return
            espera = 60 - (agora - _grade_envios[0][0]) + 0.5
        time.sleep(max(espera, 0.5))


# Progresso de cada grade sendo buscada (pedido do Alan, 13/11/2026: "Carregando... XX%").
_grade_progresso = {}  # chave -> {"feitos", "total", "lote_desde"}


def progresso_grade(tipo, lats=None, lons=None):
    """Porcentagem (0-99) da busca em andamento da grade `tipo`, ou None se nao ha' busca. Cada lote leva ~1 min
    (limite da Open-Meteo), entao o tempo dentro do lote tambem conta, ate' 95% dele."""
    p = _grade_progresso.get(tipo)
    if not p or not p["total"]:
        return None
    dentro = min((time.monotonic() - p["lote_desde"]) / 60.0, 0.95)
    return min(99, int((p["feitos"] + dentro) / p["total"] * 100))


# Grades dos mapas POR PONTO, compartilhadas (03/12/2026): antes cada conjunto de pontos (paises ligados, grade fina
# em volta das fazendas de CADA usuario) era uma grade propria buscada 3x por dia -- estourava a cota diaria gratuita
# da Open-Meteo e o mapa ficava parado no ultimo dia guardado. Agora cada ponto e' buscado 1x por dia e serve a todos.
TIPOS_GRADE = {"chuva": ("precipitation_sum", "chuva_mm_por_dia"), "nuvens": ("cloud_cover_mean", "nuvens_pct_por_dia")}
GRADE_FALHA_ESPERA = 1800  # falhou (ex.: cota estourada) = tenta de novo so' depois de 30 min


def _chave_ponto_grade(lat, lon):
    return f"{round(float(lat), 3)},{round(float(lon), 3)}"


def _valores_vigentes(entrada, hoje):
    """Valores do dia de hoje em diante (entrada de outro dia perde os dias que ja' passaram)."""
    valores, inicio = entrada.get("valores") or [], entrada.get("inicio")
    atraso = max(0, (hoje - datetime.fromisoformat(inicio).date()).days) if inicio else 0
    return valores[atraso:atraso + DIAS_GRADE]


def _montar_grade(tipo, lats, lons, campo_saida):
    hoje = _agora_cuiaba().date()
    with _lock:
        cache = _carregar()["grade_pontos"].get(tipo, {})
        saida, algum = [], False
        for lat, lon in zip(lats, lons):
            entrada = cache.get(_chave_ponto_grade(lat, lon))
            valores = _valores_vigentes(entrada, hoje) if entrada else []
            algum = algum or bool(valores)
            saida.append({"lat": lat, "lon": lon, campo_saida: valores})
    return saida, algum


def _faltando_hoje(tipo, lats, lons):
    hoje = _agora_cuiaba().date().isoformat()
    with _lock:
        cache = _carregar()["grade_pontos"].get(tipo, {})
        vistos, faltando = set(), []
        for lat, lon in zip(lats, lons):
            k = _chave_ponto_grade(lat, lon)
            if k not in vistos and (cache.get(k) or {}).get("dia") != hoje:
                vistos.add(k)
                faltando.append((lat, lon))
    return faltando


def _pode_buscar(tipo):
    with _lock:
        meta = _carregar()["grade_meta"].get(tipo) or {}
    return time.time() - meta.get("falha_em", 0) > GRADE_FALHA_ESPERA


def _buscar_pontos_grade(tipo, salvar=True):
    """Busca os pontos de `tipo` pedidos e sem o dado de hoje, em lotes; cada lote ja' fica guardado (falha no meio
    nao perde o que veio)."""
    campo_daily, _ = TIPOS_GRADE[tipo]
    hoje = _agora_cuiaba().date().isoformat()
    corte = (_agora_cuiaba().date() - timedelta(days=3)).isoformat()
    with _lock:
        cache = _carregar()["grade_pontos"].setdefault(tipo, {})
        # ponto que ninguem pede ha' 3 dias sai do arquivo (e da busca)
        for k in [k for k, v in cache.items() if v.get("pedido_em", "") < corte]:
            del cache[k]
        faltando = [tuple(float(x) for x in k.split(",")) for k, v in cache.items() if v.get("dia") != hoje]
    if not faltando:
        return
    total = -(-len(faltando) // GRADE_LOTE_PONTOS)
    _grade_progresso[tipo] = {"feitos": 0, "total": total, "lote_desde": time.monotonic()}
    try:
        for n, i in enumerate(range(0, len(faltando), GRADE_LOTE_PONTOS)):
            lote = faltando[i:i + GRADE_LOTE_PONTOS]
            params = {
                "latitude": ",".join(str(p[0]) for p in lote), "longitude": ",".join(str(p[1]) for p in lote),
                "daily": campo_daily, "forecast_days": DIAS_GRADE + 1, "timezone": "auto",
            }
            if uso_hoje() + len(lote) > LIMITE_GRADES:
                print(f"[grade {tipo}] parada: {uso_hoje()} consultas hoje (limite das grades {LIMITE_GRADES})", flush=True)
                with _lock:
                    _store["grade_meta"][tipo] = {"falha_em": time.time(), "erro": "limite diario das grades"}
                break
            _aguardar_cota_minuto(len(lote))
            try:
                resposta = _abrir_json(f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}", timeout=45)
            except Exception as exc:
                print(f"[grade {tipo}] lote {n + 1}/{total} ({len(lote)} pontos) falhou: {exc}", flush=True)
                with _lock:
                    _store["grade_meta"][tipo] = {"falha_em": time.time(), "erro": str(exc)[:200]}
                break
            respostas = resposta if isinstance(resposta, list) else [resposta]
            with _lock:
                for (lat, lon), r in zip(lote, respostas):
                    daily = r.get("daily") or {}
                    k = _chave_ponto_grade(lat, lon)
                    cache[k] = {**cache.get(k, {}), "dia": hoje, "inicio": (daily.get("time") or [None])[0],
                                "valores": (daily.get(campo_daily) or [])[:DIAS_GRADE + 1]}
            _grade_progresso[tipo].update(feitos=n + 1, lote_desde=time.monotonic())
    finally:
        _grade_progresso.pop(tipo, None)
        if salvar:
            with _lock:
                _salvar()


def _atualizar_pontos_da_grade(tipo, salvar=True):
    busca_lock = _grade_busca_locks.setdefault(tipo, threading.Lock())
    if not _pode_buscar(tipo) or not busca_lock.acquire(blocking=False):
        return
    try:
        _buscar_pontos_grade(tipo, salvar=salvar)
    finally:
        busca_lock.release()


def _grade_diaria(tipo, lats, lons, campo_daily, campo_saida, esperar=True):
    """Grade em lote (camadas de nuvens/chuva dos mapas): registra os pontos pedidos, busca na Open-Meteo so' os que
    ainda nao tem o dado de hoje e devolve a lista na ordem pedida (ponto sem dado = lista vazia). Com
    `esperar=False` a busca vai pra segundo plano e, se nenhum ponto tem dado ainda, devolve None ("carregando")."""
    hoje = _agora_cuiaba().date().isoformat()
    with _lock:
        cache = _carregar()["grade_pontos"].setdefault(tipo, {})
        for lat, lon in zip(lats, lons):
            cache.setdefault(_chave_ponto_grade(lat, lon), {})["pedido_em"] = hoje
    if _faltando_hoje(tipo, lats, lons) and _pode_buscar(tipo):
        if esperar:
            busca_lock = _grade_busca_locks.setdefault(tipo, threading.Lock())
            with busca_lock:
                if _faltando_hoje(tipo, lats, lons):
                    _buscar_pontos_grade(tipo)
        else:
            threading.Thread(target=_atualizar_pontos_da_grade, args=(tipo,), daemon=True).start()
    saida, algum = _montar_grade(tipo, lats, lons, campo_saida)
    if not algum and not esperar:
        return None
    return saida


def get_cloud_forecast_grid(lats, lons):
    """Cobertura de nuvens (6 dias) pra uma grade de pontos -- camada de
    nuvens do Mapa Interpolado (ver `_grade_diaria`)."""
    return _grade_diaria("nuvens", lats, lons, *TIPOS_GRADE["nuvens"])


def get_rain_forecast_grid(lats, lons, esperar=True):
    """Chuva acumulada (mm, 6 dias) pra uma grade de pontos -- camada de
    chuva do Mapa/Mapa Interpolado (ver `_grade_diaria`). Com
    `esperar=False`, None enquanto a busca roda em segundo plano."""
    return _grade_diaria("chuva", lats, lons, *TIPOS_GRADE["chuva"], esperar=esperar)


def _horas_observadas_por_dia(lat, lon, data_inicio, data_fim):
    registro = _ponto(lat, lon)
    if not registro:
        return {}
    hora_atual = _hora_atual_local(registro)
    por_dia = {}
    for t in sorted(registro["horas"]):
        v = registro["horas"][t]
        if t > hora_atual or v[0] is None or not (data_inicio <= t[:10] <= data_fim):
            continue
        por_dia.setdefault(t[:10], []).append(v)
    return por_dia


def get_historico_por_dia(lat, lon, data_inicio, data_fim):
    """Chuva (mm) e direcao de vento (graus) hora a hora, observados,
    entre `data_inicio` e `data_fim` ("YYYY-MM-DD", inclusive), agrupado
    por dia local -- formato {"chuva", "vento"} de
    `app._completar_clima_horario`, pra reusar
    `data_reader.contar_direcoes_vento` (ver `app._chuva_vento_ultimos_30_dias`).
    Sai da leitura diaria guardada (`_ponto`). {} se nao houver dado."""
    return {
        dia: [{"chuva": v[2], "vento": v[3]} for v in horas]
        for dia, horas in _horas_observadas_por_dia(lat, lon, data_inicio, data_fim).items()
    }


def get_historico_horario(lat, lon, data_inicio, data_fim):
    """Temperatura, umidade, chuva e direcao de vento hora a hora,
    observados, entre `data_inicio` e `data_fim` ("YYYY-MM-DD", inclusive),
    agrupado por dia local -- mesmo formato de
    `app._completar_clima_horario`. Usado pelo Risco de
    Infeccao quando o device BioScout nao tem clima pro dia. Sai da
    leitura diaria guardada (`_ponto`, historico acumulado de ate'
    `DIAS_HISTORICO_GUARDADOS` dias). {} se nao houver dado."""
    return {
        dia: [{"temp": v[0], "umidade": v[1], "chuva": v[2] or 0, "vento": v[3]} for v in horas]
        for dia, horas in _horas_observadas_por_dia(lat, lon, data_inicio, data_fim).items()
    }


# "🔄 Atualizar" do Alertas (pedido do Alan, 27/11/2026): fora dos horarios das leituras (04:45/11:45/17:45) as
# ultimas horas guardadas ainda eram PREVISAO feita na leitura anterior -- a chuva "24h" ficava parada. Estas duas
# buscam so' os ultimos 2 dias e juntam nas horas ja guardadas (o resto da leitura da janela continua igual).
def atualizar_horas_recentes(lat, lon):
    chave = _chave(lat, lon)
    with _lock:
        registro = _carregar()["pontos"].get(chave)
    if not registro or not registro.get("horas"):
        return _ponto(lat, lon, salvar=False) is not None
    params = {"latitude": lat, "longitude": lon, "hourly": _HOURLY_CAMPOS,
              "past_days": 2, "forecast_days": 1, "timezone": "auto"}
    try:
        data = _abrir_json(f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}", timeout=30)
    except Exception:
        return False
    hourly = data.get("hourly", {})
    colunas = [hourly.get(c) or [] for c in ("temperature_2m", "relative_humidity_2m", "precipitation", "wind_direction_10m")]
    novas = {t: [col[i] if i < len(col) else None for col in colunas] for i, t in enumerate(hourly.get("time", []))}
    if not novas:
        return False
    with _lock:
        registro = dict(_store["pontos"].get(chave) or registro)
        horas = dict(registro.get("horas") or {})
        horas.update(novas)
        registro["horas"] = horas
        _store["pontos"][chave] = registro
    return True


def atualizar_estacao_recente(country_code, codigo, uf):
    if not estacoes_dados.configurado(country_code):
        return False
    chave = f"{country_code}:{codigo}"
    with _lock:
        registro = _carregar()["estacoes"].get(chave)
    if not registro or not registro.get("horas"):
        return _estacao(country_code, codigo, uf, salvar=False) is not None
    hoje = _agora_cuiaba().date()
    try:
        novas, fonte = estacoes_dados.buscar_horas(country_code, codigo, uf, (hoje - timedelta(days=1)).isoformat(),
                                                   hoje.isoformat())
    except Exception:
        return False
    with _lock:
        registro = dict(_store["estacoes"].get(chave) or registro)
        horas = dict(registro.get("horas") or {})
        horas.update(novas)
        registro.update(horas=horas, fonte=fonte)
        _store["estacoes"][chave] = registro
    return True


def horas_guardadas(tipo, chave):
    """Copia das horas JA' GUARDADAS (sem nenhuma chamada de rede) -- usado pela Inteligencia Fitossanitaria
    (`inteligencia.clima_diario`). `tipo` = "pontos" (Open-Meteo, chave "lat,lon" de `_chave`) ou "estacoes"
    ("pais:codigo"). Devolve (horas {"AAAA-MM-DDTHH:MM": [temp, ur, chuva, vento]}, hoje local "AAAA-MM-DD", fonte)
    -- hoje pelo fuso da coordenada (estacao oficial, sem fuso guardado = Cuiaba)."""
    with _lock:
        registro = _carregar()[tipo].get(chave) or {}
        horas = dict(registro.get("horas") or {})
    offset = registro.get("utc_offset")
    hoje = _hora_atual_local({"utc_offset": -4 * 3600 if offset is None else offset})[:10]
    return horas, hoje, registro.get("fonte")


def hora_atual_guardada(tipo, chave):
    """Hora local de agora ("AAAA-MM-DDTHH:00") pelo fuso guardado do ponto (sem fuso = Cuiaba): horas antes
    dela sao observadas, a partir dela previsao."""
    with _lock:
        offset = (_carregar()[tipo].get(chave) or {}).get("utc_offset")
    return _hora_atual_local({"utc_offset": -4 * 3600 if offset is None else offset})


def prob_chuva_guardada(tipo, chave):
    """{dia: probabilidade de chuva %} ja' guardada do ponto (sem rede): a da leitura principal e, nos dias sem
    ela, a dos "extras" (MET Norway nao tem probabilidade). Estacao oficial nao tem = {}."""
    with _lock:
        registro = _carregar()[tipo].get(chave) or {}
        daily = dict(registro.get("daily") or {})
        extras = dict((registro.get("extras_dia") or {}).get("precipitation_probability_max") or {})
    resultado = dict(extras)
    for dia, valor in zip(daily.get("time") or [], daily.get("precipitation_probability_max") or []):
        if valor is not None:
            resultado[dia] = valor
    return resultado


def buscar_arquivo(lat, lon, inicio, fim):
    """Clima horario de dias passados na base de arquivo da Open-Meteo (reanalise; os ultimos ~5 dias ainda nao
    estao la'). Devolve {"AAAA-MM-DDTHH:MM": [temp, ur, chuva, vento]} na hora local da coordenada. Levanta
    CotaEsgotada quando o dia passou de LIMITE_ARQUIVO."""
    params = {"latitude": lat, "longitude": lon, "start_date": inicio, "end_date": fim,
              "hourly": _HOURLY_CAMPOS, "timezone": "auto"}
    data = _abrir_json(f"{ARCHIVE_URL}?{urllib.parse.urlencode(params)}", timeout=60)
    hourly = data.get("hourly", {})
    colunas = [hourly.get(c) or [] for c in ("temperature_2m", "relative_humidity_2m", "precipitation",
                                             "wind_direction_10m")]
    return {t: [col[i] if i < len(col) else None for col in colunas] for i, t in enumerate(hourly.get("time", []))}


def chave_ponto(lat, lon):
    return _chave(lat, lon)


def salvar():
    with _lock:
        _salvar()
