"""Esquema do banco (SQLite) e funcoes de acesso a usuarios/permissoes/fazendas."""
import copy
import functools
import json
import os
import sqlite3
import unicodedata
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from flask import g, has_app_context
from werkzeug.security import generate_password_hash

import data_reader


def _agora_cuiaba():
    """'YYYY-MM-DD HH:MM:SS' no horario de Cuiaba-MT (UTC-4, sem horario
    de verao -- por isso um deslocamento fixo, sem precisar de zoneinfo).
    Calculado em Python a partir do UTC real (`datetime.now(timezone.utc)`),
    NUNCA via um default `datetime('now', ...)` na definicao da tabela --
    esses defaults ficam "congelados" no valor de quando aquela tabela foi
    criada em cada banco (`CREATE TABLE IF NOT EXISTS` nao re-aplica o
    default numa tabela que ja existe), entao mudar o texto do default no
    codigo nunca corrigia um banco que ja tivesse a tabela -- foi
    exatamente isso que deixou o historico de envios de WhatsApp em UTC
    por muito tempo mesmo depois de duas tentativas de correcao via SQL."""
    return (datetime.now(timezone.utc) - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S")


def fmt_data_br(value):
    """Converte "YYYY-MM-DD" ou "YYYY-MM-DD HH:MM:SS" (formatos usados
    internamente pelos dados/banco) pro padrao brasileiro dd/mm/aa (ou
    dd/mm/aa HH:MM, se tiver hora) -- usado em toda tela/relatorio que
    mostra uma data pro usuario (registrado como filtro Jinja "data_br"
    em app.py, e chamado direto aqui pelo export_excel.py e por rotas
    que montam texto antes de renderizar, ex. o Mapa). Devolve o valor
    original se nao reconhecer o formato, nunca quebra a pagina por
    causa disso."""
    if not value:
        return value
    text = str(value).strip()
    for fmt_in, fmt_out in (
        ("%Y-%m-%d %H:%M:%S", "%d/%m/%y %H:%M"),
        ("%Y-%m-%dT%H:%M:%S", "%d/%m/%y %H:%M"),
        ("%Y-%m-%d", "%d/%m/%y"),
    ):
        try:
            return datetime.strptime(text, fmt_in).strftime(fmt_out)
        except ValueError:
            continue
    return value


def parse_data_flexivel(value):
    """Tenta reconhecer `value` como uma data (ISO `YYYY-MM-DD`, ou
    formato brasileiro `dd/mm/aaaa`/`dd/mm/aa`) e devolve sempre em ISO
    -- ou `None` se nao for nenhum desses formatos. A STRING INTEIRA
    precisa bater com o formato (nao extrai uma data de dentro de um
    texto maior, tipo "12/03 - comprado atrasado" -- de proposito, pra
    nao criar falso positivo). Usado em dois lugares: (1) normalizar pra
    ISO um valor antigo salvo como texto livre antes de mostrar num
    `<input type="date">` (que so' aceita ISO, senao fica em branco); e
    (2) decidir se uma linha de Plantio/Aplicacoes/Produtos entra na
    correlacao de atividades da aba "Relatorio Diario" do Excel (ver
    `export_excel._atividades_por_site_dia`) -- so' produtos com uma
    data DE VERDADE em `data_anotacao` entram (esse campo tambem aceita
    anotacao livre, de proposito, entao a maioria nao vai bater aqui, o
    que e' o comportamento certo). Ano de 2 digitos (`dd/mm/aa`) segue a
    regra padrao do Python: 00-68 vira 2000-2068, 69-99 vira 1969-1999."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt_in in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(text, fmt_in).date().isoformat()
        except ValueError:
            continue
    return None


def fmt_telefone_br(value):
    """Formata um telefone salvo como so' digitos (DDI+DDD+numero, ex.:
    '5566996319500') no padrao "(55)66-99631-9500" -- usado em toda
    tela/relatorio que mostra telefone de usuario ou subordinado
    (registrado como filtro Jinja "telefone_br" em app.py, e chamado
    direto aqui pelo export_excel.py). So' formata os dois tamanhos
    normais de numero brasileiro (13 digitos = DDI+DDD+9 digitos movel;
    12 digitos = DDI+DDD+8 digitos fixo/antigo) -- fora isso, devolve o
    valor original em vez de arriscar formatar errado."""
    if not value:
        return value
    digitos = "".join(ch for ch in str(value) if ch.isdigit())
    if len(digitos) not in (12, 13):
        return value
    ddi, ddd, numero = digitos[:2], digitos[2:4], digitos[4:]
    meio = 5 if len(numero) == 9 else 4
    if ddi == "55":
        # Brasil: "(66)99631-9500" em todo o site (pedido do Alan, 08/11/2026)
        return f"({ddd}){numero[:meio]}-{numero[meio:]}"
    return f"({ddi}){ddd}-{numero[:meio]}-{numero[meio:]}"

# Local (padrao): banco fica do lado do codigo, em webapp/bioscout_web.db --
# nada muda pra quem ja usa assim. Hospedado (Railway/Render), o disco do
# container e' apagado a cada deploy -- BIOSCOUT_DB_PATH deve apontar pra
# um caminho dentro de um volume persistente (ex.: /data/bioscout_web.db),
# senao TODO usuario/permissao/fazenda virtual cadastrado pelo site some no
# proximo deploy.
DB_PATH = Path(os.environ.get("BIOSCOUT_DB_PATH", str(Path(__file__).parent / "bioscout_web.db")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


class _Conexao(sqlite3.Connection):
    """Toda gravacao passa por commit(): limpa o cache por requisicao
    (`_cache_requisicao`) pra leitura seguinte na mesma tela ver o dado novo."""

    def commit(self):
        super().commit()
        limpar_cache_requisicao()


def limpar_cache_requisicao():
    if has_app_context():
        g.pop("_models_cache", None)


def _cache_requisicao(func):
    """Leituras "busca tudo" chamadas varias vezes na mesma tela (ex.:
    Recomendacoes relia as fazendas virtuais e as estacoes escolhidas uma
    vez por fazenda): guarda o resultado em `flask.g` durante a requisicao
    (mesmo padrao do CLAUDE.md, "Cache por requisicao via flask.g"). Devolve
    copia -- quem chama pode alterar a lista/dict a vontade."""
    @functools.wraps(func)
    def wrapped():
        if not has_app_context():
            return func()
        cache = g.setdefault("_models_cache", {})
        if func.__name__ not in cache:
            cache[func.__name__] = func()
        return copy.deepcopy(cache[func.__name__])
    return wrapped


_wal_ligado = False


def get_db():
    global _wal_ligado
    conn = sqlite3.connect(DB_PATH, timeout=10, factory=_Conexao)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL deixa leitura (paineis, mapa, etc) rolar junto com escrita
    # (autosave, agendador de WhatsApp) sem uma travar a outra -- sem isso,
    # duas conexoes gravando quase ao mesmo tempo podem colidir com
    # "database is locked" e a edicao do usuario se perde sem retry. O modo
    # WAL fica gravado no arquivo: basta ligar uma vez por processo.
    if not _wal_ligado:
        conn.execute("PRAGMA journal_mode = WAL")
        _wal_ligado = True
    return conn


BACKUP_DIR = DB_PATH.parent / "backups"
BACKUP_DIAS = 7
BACKUP_HORA = 3  # Cuiaba -- depois da busca da madrugada, antes dos envios das 5h


def copiar_banco(destino):
    """Copia consistente do banco (API de backup do SQLite -- funciona
    com o site no ar, sem travar quem esta lendo/gravando)."""
    origem = get_db()
    try:
        alvo = sqlite3.connect(destino)
        try:
            origem.backup(alvo)
        finally:
            alvo.close()
    finally:
        origem.close()


def restaurar_banco(origem):
    """Substitui o conteudo do banco pelo de `origem` (arquivo .db ja
    conferido por quem chama), guardando antes uma copia do atual em
    `BACKUP_DIR`. So' usado no ambiente de teste (QAP) -- ver
    `app.admin_restaurar_backup`."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    agora = datetime.strptime(_agora_cuiaba(), "%Y-%m-%d %H:%M:%S")
    copiar_banco(BACKUP_DIR / f"antes-restauracao-{agora:%Y%m%d-%H%M%S}.db")
    fonte = sqlite3.connect(origem)
    try:
        alvo = get_db()
        try:
            fonte.backup(alvo)
        finally:
            alvo.close()
    finally:
        fonte.close()
    global _wal_ligado
    _wal_ligado = False  # arquivo restaurado: liga o WAL de novo na proxima conexao
    limpar_cache_requisicao()
    init_db()  # backup de versao anterior do site ganha as colunas novas


def fazer_backup_diario():
    """Um backup por dia em `BACKUP_DIR` (a partir de `BACKUP_HORA`),
    guardando so' os `BACKUP_DIAS` mais recentes (Fase 0 do plano de
    migracao, ver CLAUDE.md). Mesmo volume do banco: protege contra
    erro/migracao ruim, nao contra perder o volume -- pra isso, o botao
    "Baixar backup do banco" da aba Exportar."""
    agora = datetime.strptime(_agora_cuiaba(), "%Y-%m-%d %H:%M:%S")
    if agora.hour < BACKUP_HORA:
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    destino = BACKUP_DIR / f"{DB_PATH.stem}-{agora:%Y%m%d}.db"
    if destino.exists():
        return None
    temporario = destino.with_suffix(".tmp")
    copiar_banco(temporario)
    temporario.replace(destino)
    for antigo in sorted(BACKUP_DIR.glob(f"{DB_PATH.stem}-*.db"))[:-BACKUP_DIAS]:
        antigo.unlink()
    return destino


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            email TEXT,
            telefone TEXT,
            whatsapp_apikey TEXT,  -- vestigio da epoca do CallMeBot, sem uso desde o whatsapp-bridge
            whatsapp_pausado INTEGER NOT NULL DEFAULT 0,
            temp_password_hash TEXT,  -- senha temporaria de "esqueci a senha" (ver set_user_temp_password) -- NAO substitui password_hash, so' um 2o jeito de entrar ate' ser usada ou expirar
            temp_password_expires_at TEXT
        );

        CREATE TABLE IF NOT EXISTS sites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT UNIQUE NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS virtual_farms (
            site_name TEXT PRIMARY KEY,
            nome TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            raio_km REAL NOT NULL,
            criado_em TEXT NOT NULL,
            criado_por TEXT,
            tipo TEXT NOT NULL DEFAULT 'doenca'
        );

        CREATE TABLE IF NOT EXISTS pontos_estudo (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            raio_km REAL NOT NULL,
            country_code TEXT NOT NULL DEFAULT 'BR',
            criado_em TEXT NOT NULL,
            criado_por TEXT
        );

        CREATE TABLE IF NOT EXISTS user_site_permissions (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
            PRIMARY KEY (user_id, site_id)
        );

        CREATE TABLE IF NOT EXISTS subordinados (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            nome TEXT NOT NULL,
            telefone TEXT NOT NULL,
            whatsapp_pausado INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS subordinado_report_permissions (
            subordinado_id INTEGER NOT NULL REFERENCES subordinados(id) ON DELETE CASCADE,
            site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
            PRIMARY KEY (subordinado_id, site_id)
        );

        CREATE TABLE IF NOT EXISTS user_report_permissions (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
            PRIMARY KEY (user_id, site_id)
        );

        CREATE TABLE IF NOT EXISTS recommendation_notes (
            site_name TEXT NOT NULL,
            doenca TEXT NOT NULL,
            nota TEXT,
            updated_at TEXT,
            PRIMARY KEY (site_name, doenca)
        );

        CREATE TABLE IF NOT EXISTS site_climate_notes (
            site_name TEXT PRIMARY KEY,
            nota TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS disease_translations (
            display_name_en TEXT PRIMARY KEY,
            nome_pt TEXT NOT NULL,
            nome_cientifico TEXT,
            condicoes_germinacao TEXT,
            germ_temp_min REAL,
            germ_temp_max REAL,
            germ_ur_min REAL,
            germ_molhamento_horas REAL,
            germ_agua_livre_inibe INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS user_prefs (
            user_id INTEGER NOT NULL,
            chave TEXT NOT NULL,
            valor TEXT,
            PRIMARY KEY (user_id, chave)
        );

        CREATE TABLE IF NOT EXISTS whatsapp_schedule (
            site_name TEXT NOT NULL,
            weekday INTEGER NOT NULL,
            PRIMARY KEY (site_name, weekday)
        );

        CREATE TABLE IF NOT EXISTS whatsapp_schedule_pdf (
            site_name TEXT NOT NULL,
            weekday INTEGER NOT NULL,
            PRIMARY KEY (site_name, weekday)
        );

        CREATE TABLE IF NOT EXISTS whatsapp_envio_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            destinatario TEXT,
            telefone TEXT,
            ok INTEGER NOT NULL,
            mensagem TEXT,
            -- so' uma rede de seguranca -- `log_whatsapp_envio` sempre manda
            -- o valor certo explicito (`_agora_cuiaba()`), sem depender
            -- deste default (que, alias, so vale pra tabela NOVA -- um banco
            -- que ja tivesse essa tabela fica com o default antigo pra
            -- sempre, ver `_agora_cuiaba`).
            criado_em TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS fungicida_overrides (
            doenca TEXT NOT NULL,
            tipo TEXT NOT NULL,
            idx INTEGER NOT NULL,
            ingrediente TEXT NOT NULL,
            classe TEXT NOT NULL,
            removido INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (doenca, tipo, idx)
        );

        CREATE TABLE IF NOT EXISTS fungicida_ordem (
            doenca TEXT NOT NULL,
            tipo TEXT NOT NULL,
            posicao INTEGER NOT NULL,
            idx_original INTEGER NOT NULL,
            PRIMARY KEY (doenca, tipo, posicao)
        );

        CREATE TABLE IF NOT EXISTS fungicida_registro_bloqueado (
            doenca TEXT NOT NULL,
            tipo TEXT NOT NULL,
            idx INTEGER NOT NULL,
            cultura TEXT NOT NULL,
            PRIMARY KEY (doenca, tipo, idx, cultura)
        );

        CREATE TABLE IF NOT EXISTS fungicida_nota_doenca (
            doenca TEXT PRIMARY KEY,
            nota TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS fungicida_monitoramento (
            doenca TEXT PRIMARY KEY,
            texto TEXT NOT NULL
        );

        DROP TABLE IF EXISTS fungicida_importado;

        CREATE TABLE IF NOT EXISTS fungicida_importado_item (
            doenca TEXT NOT NULL,
            tipo TEXT NOT NULL,
            idx INTEGER NOT NULL,
            ingrediente TEXT NOT NULL,
            PRIMARY KEY (doenca, tipo, idx)
        );

        CREATE TABLE IF NOT EXISTS farm_produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            safra TEXT NOT NULL DEFAULT 'safra1',
            momento TEXT NOT NULL,
            tipo TEXT NOT NULL,
            nome TEXT,
            ingrediente_ativo TEXT
        );

        CREATE TABLE IF NOT EXISTS farm_plantio (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            safra TEXT NOT NULL,
            data_plantio TEXT,
            talhao TEXT,
            variedade TEXT,
            ciclo_dias TEXT
        );

        CREATE TABLE IF NOT EXISTS farm_aplicacoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            safra TEXT NOT NULL,
            data_aplicacao TEXT,
            talhao TEXT,
            fungicidas_quimicos TEXT,
            fungicidas_biologicos TEXT
        );

        -- Catalogo de produtos/variedades pra autocompletar (Produtos,
        -- Aplicacoes, Plantio -- ver _catalogar_produto/_catalogar_variedade)
        -- cresce sozinho a cada save, nao tem tela de administracao propria.
        -- ingrediente_ativo nunca fica NULL (sempre '' se nao informado) --
        -- evita a semantica "NULL != NULL" do SQLite quebrar o UNIQUE.
        CREATE TABLE IF NOT EXISTS catalogo_produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL,
            nome TEXT NOT NULL,
            ingrediente_ativo TEXT NOT NULL DEFAULT '',
            atualizado_em TEXT NOT NULL,
            UNIQUE (tipo, nome, ingrediente_ativo)
        );
        CREATE INDEX IF NOT EXISTS idx_catalogo_produtos_tipo ON catalogo_produtos(tipo);

        CREATE TABLE IF NOT EXISTS catalogo_variedades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL UNIQUE,
            atualizado_em TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS farm_espacamento_plantio (
            site_name TEXT NOT NULL,
            safra TEXT NOT NULL,
            espacamento TEXT,
            PRIMARY KEY (site_name, safra)
        );

        CREATE TABLE IF NOT EXISTS farm_culturas (
            site_name TEXT NOT NULL,
            safra TEXT NOT NULL,
            cultura TEXT,
            updated_at TEXT,
            PRIMARY KEY (site_name, safra)
        );

        CREATE TABLE IF NOT EXISTS culturas (
            slot INTEGER PRIMARY KEY,
            nome TEXT
        );

        CREATE TABLE IF NOT EXISTS doenca_fusoes (
            origem_en TEXT PRIMARY KEY,
            destino_en TEXT NOT NULL,
            origem_pt TEXT,
            dados TEXT,
            criado_em TEXT
        );

        CREATE TABLE IF NOT EXISTS doenca_cultura (
            doenca_en TEXT NOT NULL,
            cultura TEXT NOT NULL,
            PRIMARY KEY (doenca_en, cultura)
        );

        CREATE TABLE IF NOT EXISTS doenca_pais (
            doenca_en TEXT NOT NULL,
            country_code TEXT NOT NULL,
            PRIMARY KEY (doenca_en, country_code)
        );

        CREATE TABLE IF NOT EXISTS paises_doenca_slots (
            slot INTEGER PRIMARY KEY,
            nome TEXT
        );

        CREATE TABLE IF NOT EXISTS weather_station_overrides (
            site_name TEXT PRIMARY KEY,
            estacao_codigo TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS site_country_overrides (
            site_name TEXT PRIMARY KEY,
            country_code TEXT NOT NULL DEFAULT 'BR'
        );

        CREATE TABLE IF NOT EXISTS site_display_names (
            site_name TEXT PRIMARY KEY,
            nome_exibicao TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS farm_ndvi_area (
            site_name TEXT PRIMARY KEY,
            imagem BLOB,
            imagem_gerada_em TEXT
        );

        CREATE TABLE IF NOT EXISTS farm_ndvi_car (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            nome TEXT NOT NULL,
            kml TEXT NOT NULL,
            criado_em TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_farm_ndvi_car_site ON farm_ndvi_car(site_name);

        CREATE TABLE IF NOT EXISTS farm_ndvi_historico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            data_alvo TEXT NOT NULL,
            imagem BLOB NOT NULL,
            gerado_em TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_farm_ndvi_historico_site ON farm_ndvi_historico(site_name);

        CREATE TABLE IF NOT EXISTS ndvi_agendamento (
            site_name TEXT PRIMARY KEY,
            frequencia TEXT NOT NULL,
            proxima_execucao TEXT NOT NULL,
            hora INTEGER NOT NULL DEFAULT 7
        );

        CREATE TABLE IF NOT EXISTS ndvi_whatsapp_ativos (
            site_name TEXT NOT NULL,
            telefone TEXT NOT NULL,
            PRIMARY KEY (site_name, telefone)
        );

        CREATE TABLE IF NOT EXISTS whatsapp_schedule_horarios (
            site_name TEXT PRIMARY KEY,
            hora_texto INTEGER NOT NULL DEFAULT 7,
            hora_pdf INTEGER NOT NULL DEFAULT 7,
            minuto_texto INTEGER NOT NULL DEFAULT 0,
            minuto_pdf INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS site_solo_cache (
            site_name TEXT PRIMARY KEY,
            classe TEXT,
            ordem TEXT,
            fonte TEXT,
            resolvido_em TEXT NOT NULL
        );

        -- Fila de envio manual escalonado: quando o botao "Enviar por
        -- WhatsApp" manda pra uma fazenda com VARIOS destinatarios, so' o
        -- primeiro sai na hora -- os demais viram uma linha aqui, cada um
        -- com seu proprio horario futuro (ver RECIPIENT_STAGGER_HORAS em
        -- app.py), e sao disparados pelo mesmo loop de fundo do
        -- agendamento diario (`_run_manual_whatsapp_fila`). Evita mandar
        -- pra varios numeros NOVOS em sequencia rapida, que o WhatsApp
        -- trata como rajada de robo e passa a reter a entrega (ver
        -- MIN_DELAY_MS em whatsapp-bridge/index.js -- esse problema e' o
        -- MESMO, so' que entre destinatarios da mesma fazenda em vez de
        -- entre fazendas diferentes).
        CREATE TABLE IF NOT EXISTS whatsapp_manual_fila (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            safra TEXT,
            telefone TEXT NOT NULL,
            rotulo TEXT,
            enviar_texto INTEGER NOT NULL,
            enviar_pdf INTEGER NOT NULL,
            disparar_em TEXT NOT NULL,
            criado_em TEXT NOT NULL
        );

        -- Assinatura do app (clientes que se cadastram e pagam sozinhos,
        -- `users.is_cliente=1`): planos editaveis pelo Master, uma
        -- assinatura por cliente (cobranca no Asaas) e os pontos (lavouras)
        -- que o cliente marca no mapa -- o risco de cada ponto e' estimado
        -- por interpolacao das fazendas reais (nunca o dado bruto delas).
        CREATE TABLE IF NOT EXISTS planos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            descricao TEXT NOT NULL DEFAULT '',
            valor REAL NOT NULL DEFAULT 0,
            ciclo TEXT NOT NULL DEFAULT 'MONTHLY',
            max_pontos INTEGER NOT NULL DEFAULT 1,
            raio_km REAL NOT NULL DEFAULT 50,
            recursos TEXT NOT NULL DEFAULT '[]',
            ativo INTEGER NOT NULL DEFAULT 1,
            ordem INTEGER NOT NULL DEFAULT 0
        );

        -- Pre-cadastro publico (/solicitar-acesso, pedido do Alan, 30/10/2026):
        -- ninguem cria conta sozinho -- o Master aprova (vira users) ou
        -- recusa em Configuracoes > Solicitacoes de acesso.
        CREATE TABLE IF NOT EXISTS solicitacoes_acesso (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            email TEXT,
            telefone TEXT,
            cpf_cnpj TEXT,
            tipo TEXT NOT NULL,  -- 'usuario' ou 'cliente'
            plano_id INTEGER REFERENCES planos(id),
            empresa TEXT,
            cidade TEXT,
            uf TEXT,
            culturas TEXT,
            area_ha REAL,
            consultor INTEGER NOT NULL DEFAULT 0,
            regiao TEXT,
            mensagem TEXT,
            status TEXT NOT NULL DEFAULT 'pendente',  -- 'pendente', 'aprovada', 'recusada'
            criado_em TEXT NOT NULL,
            decidido_em TEXT,
            decidido_por TEXT,
            user_id INTEGER
        );

        -- Base de antenas (ERBs) da 1a versao do sinal de celular; trocada
        -- pelos mapas de cobertura da Anatel (`sinal_celular.py`).
        DROP TABLE IF EXISTS erbs;

        CREATE TABLE IF NOT EXISTS assinaturas (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            plano_id INTEGER REFERENCES planos(id),
            status TEXT NOT NULL DEFAULT 'pendente',
            pago_ate TEXT,
            cpf_cnpj TEXT,
            asaas_customer_id TEXT,
            asaas_subscription_id TEXT,
            cortesia_ate TEXT,  -- acesso liberado a mao pelo Master (sem cobranca), alem do que foi pago
            criado_em TEXT NOT NULL,
            atualizado_em TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS assinatura_pagamentos (
            asaas_payment_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            valor REAL,
            status TEXT,
            vencimento TEXT,
            invoice_url TEXT,
            atualizado_em TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS cliente_pontos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            nome TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            cultura TEXT NOT NULL DEFAULT '',
            criado_em TEXT NOT NULL
        );

        -- Plano das fazendas criadas no Mapas de Estudo (pedido do Alan,
        -- 09/11/2026): sem cobranca = validade digitada; com cobranca =
        -- assinatura propria no Asaas e validade = 1 ano do pagamento.
        CREATE TABLE IF NOT EXISTS planos_fazenda (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL UNIQUE,
            plano_id INTEGER,
            validade TEXT,
            cobrar INTEGER NOT NULL DEFAULT 0,
            pagador_nome TEXT, cpf_cnpj TEXT, email TEXT, celular TEXT,
            area_ha REAL,
            asaas_customer_id TEXT, asaas_subscription_id TEXT,
            status TEXT, pago_ate TEXT, link_fatura TEXT,
            atualizado_em TEXT
        );
        """
    )
    try:
        conn.execute("ALTER TABLE ndvi_agendamento ADD COLUMN hora INTEGER NOT NULL DEFAULT 7")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao, ou pela CREATE TABLE acima)
    # farm_sulco_plantio (campo unico de texto livre pro sulco de plantio)
    # foi substituida por "sulco" virar um momento normal de farm_produtos
    # (mesma grade de TS/Folha, com produtos quimicos/biologicos) -- essa
    # tabela chegou a existir em producao por pouco tempo, entao o DROP
    # cuida de limpar quem ja tiver ela criada.
    conn.execute("DROP TABLE IF EXISTS farm_sulco_plantio")
    for coluna in ("talhao TEXT", "caixa INTEGER"):  # TS/Sulco/Folha em boxes (12/11/2026)
        try:
            conn.execute(f"ALTER TABLE farm_produtos ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute("ALTER TABLE pontos_estudo ADD COLUMN grupo_economico TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE fungicida_monitoramento ADD COLUMN objetivo TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE fungicida_monitoramento ADD COLUMN fonte TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE disease_translations ADD COLUMN nome_cientifico TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        # condicoes_germinacao (texto livre): legado -- desde que os
        # limites numericos abaixo foram adicionados, o texto exibido na
        # aba Doencas/Manejo e' gerado a partir deles (uma coluna so' pra
        # nao arriscar o texto ficar dessincronizado do que a luz de risco
        # realmente usa). A coluna continua existindo no banco (dado
        # antigo, inofensivo) mas o app nao le nem escreve mais nela.
        conn.execute("ALTER TABLE disease_translations ADD COLUMN condicoes_germinacao TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    for coluna, tipo in [
        ("germ_temp_min", "REAL"), ("germ_temp_max", "REAL"), ("germ_ur_min", "REAL"),
        ("germ_molhamento_horas", "REAL"), ("germ_agua_livre_inibe", "INTEGER NOT NULL DEFAULT 0"),
        ("criado_em", "TEXT"),  # quando a doenca entrou (destaque de "nova" por 3 dias, 11/11/2026)
        # Nome trocado a mao em Doencas/Culturas: nunca mais e' traduzido sozinho (pedido do Alan, 13/11/2026).
        ("nome_editado", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        try:
            conn.execute(f"ALTER TABLE disease_translations ADD COLUMN {coluna} {tipo}")
        except sqlite3.OperationalError:
            pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        # Status vindo do webhook da Meta (entregue/lido/falhou) -- pedido do Alan, 13/11/2026.
        conn.execute("ALTER TABLE whatsapp_envio_log ADD COLUMN status_meta TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    conn.execute(
        "CREATE TABLE IF NOT EXISTS whatsapp_recebidas (id INTEGER PRIMARY KEY AUTOINCREMENT, telefone TEXT, "
        "nome TEXT, texto TEXT, criado_em TEXT)"
    )
    try:
        conn.execute("ALTER TABLE farm_produtos ADD COLUMN data_anotacao TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE farm_produtos ADD COLUMN safra TEXT NOT NULL DEFAULT 'safra1'")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN telefone TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN whatsapp_apikey TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        # "Ver dados a partir de" (pedido do Alan, 18/11/2026): leituras antes dessa data somem pro usuario.
        conn.execute("ALTER TABLE users ADD COLUMN dados_desde TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE farm_ndvi_historico ADD COLUMN cobertura_nuvens REAL")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE farm_ndvi_historico ADD COLUMN thumbnail BLOB")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        # CAR que entra no NDVI (recorte de area grande, pedido do Alan, 17/11/2026).
        conn.execute("ALTER TABLE farm_ndvi_car ADD COLUMN usar INTEGER NOT NULL DEFAULT 1")
    except sqlite3.OperationalError:
        pass
    try:
        # Estacao escolhida pode ser do INMET (Brasil) ou da DMC (Chile) --
        # sem essa coluna, um codigo de estacao chileno colidiria com a
        # numeracao do INMET. Default 'BR' preserva o comportamento de
        # sempre pras escolhas ja feitas antes dessa coluna existir.
        conn.execute("ALTER TABLE weather_station_overrides ADD COLUMN country_code TEXT NOT NULL DEFAULT 'BR'")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        # 'doenca' (padrao/legado) interpola concentracao de doenca (IDW)
        # das fazendas reais no raio, igual sempre foi. 'clima' e' um
        # ponto que existe SO' pra dar ao cliente uma referencia de clima
        # (previsao/risco via Open-Meteo ou estacao oficial escolhida) --
        # nao tenta interpolar doenca nenhuma, e por isso aparece no mapa
        # mesmo sem fazenda real por perto (ver `mapa_interpolado` em
        # app.py, pedido explicito do usuario).
        conn.execute("ALTER TABLE virtual_farms ADD COLUMN tipo TEXT NOT NULL DEFAULT 'doenca'")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN whatsapp_pausado INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN temp_password_hash TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN temp_password_expires_at TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE subordinados ADD COLUMN whatsapp_pausado INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        # Niveis de acesso (pedido do Alan, 19/10/2026): Usuario (is_admin=0),
        # Administrador (is_admin=1) e Master (is_master=1, sempre com
        # is_admin=1). So' o Alan designa Master; ele e' sempre Master.
        conn.execute("ALTER TABLE users ADD COLUMN is_master INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    conn.execute("UPDATE users SET is_master = 1, is_admin = 1 WHERE username = ?", (MASTER_PRINCIPAL,))
    try:
        # Fazenda estimada criada pra lavoura do cliente (recurso "fazenda_estimada").
        conn.execute("ALTER TABLE cliente_pontos ADD COLUMN site_name TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    try:
        # De qual assinatura do Asaas e' cada pagamento (credito no upgrade -- pedido do Alan, 08/11/2026).
        conn.execute("ALTER TABLE assinatura_pagamentos ADD COLUMN subscription_id TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    # Fazenda adicional do cliente (pedido do Alan, 08/11/2026): cobranca propria
    # pela area a mais, Free de 7 dias e depois so' com pagamento.
    for tabela, coluna in (("cliente_pontos", "area_preco_ha REAL"), ("cliente_pontos", "adicional_status TEXT"),
                           ("cliente_pontos", "adicional_subscription_id TEXT"), ("cliente_pontos", "adicional_total REAL"),
                           ("cliente_pontos", "adicional_moeda TEXT"), ("cliente_pontos", "adicional_pago_ate TEXT"),
                           ("assinatura_pagamentos", "ponto_id INTEGER"), ("assinaturas", "forma_pagamento TEXT")):
        try:
            conn.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass  # coluna ja existe
    # Culturas e area de cada local de plantio informado no cadastro (pedido do Alan, 08/11/2026).
    for coluna in ("culturas TEXT", "area_ha REAL", "cidade TEXT", "uf TEXT"):
        try:
            conn.execute(f"ALTER TABLE cliente_pontos ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass  # coluna ja existe
    try:
        # Moeda do valor do plano: BRL ou USD (pedido do Alan, 07/11/2026).
        conn.execute("ALTER TABLE planos ADD COLUMN moeda TEXT NOT NULL DEFAULT 'BRL'")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    try:
        # Preco calculado pela area plantada do cliente, na tabela de apoio
        # (pedido do Alan, 08/11/2026) -- ja' nasce ligado no Premium.
        conn.execute("ALTER TABLE planos ADD COLUMN preco_por_area INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE planos SET preco_por_area = 1 WHERE lower(nome) = 'premium'")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    try:
        # Fazenda que ja' existia (BioScout ou Mapas de Estudo) ligada a um cadastro
        # pelo Master em Gerenciar Clientes (pedido do Alan, 09/11/2026): nunca e'
        # apagada junto com o cadastro, so' desligada.
        conn.execute("ALTER TABLE cliente_pontos ADD COLUMN vinculada INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    try:
        # Subordinado indicado pelo proprio cliente (cadastro/app, ate' 2) x incluido
        # pela equipe na aba Usuarios (sem limite) -- o app so' troca os dele (10/11/2026).
        conn.execute("ALTER TABLE subordinados ADD COLUMN pelo_cliente INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE subordinados SET pelo_cliente = 1 WHERE owner_user_id IN (SELECT id FROM users WHERE is_cliente = 1)")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    # Dados das fazendas ainda sem cadastro (mesmos campos de cliente_pontos).
    conn.execute("CREATE TABLE IF NOT EXISTS fazendas_dados (site_name TEXT PRIMARY KEY, cidade TEXT, uf TEXT,"
                 " culturas TEXT, area_ha REAL, atualizado_em TEXT)")
    try:
        # Grupo de fazenda ainda sem cadastro (agrupa em Recomendacoes; pedido do Alan, 09/11/2026).
        conn.execute("ALTER TABLE fazendas_dados ADD COLUMN grupo_economico TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    try:
        # Grupo economico da fazenda do Mapas de Estudo (agrupa em Recomendacoes; pedido do Alan, 09/11/2026).
        conn.execute("ALTER TABLE planos_fazenda ADD COLUMN grupo_economico TEXT")
    except sqlite3.OperationalError:
        pass  # coluna ja existe
    # Planos padrao e nomes novos so' UMA vez (pedido do Alan, 13/11/2026): antes o init_db
    # recriava pelo nome a cada subida -- plano renomeado/excluido na tela voltava.
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'planos_padrao_feitos'").fetchone():
        # Nomes novos (pedido do Alan, 09/11/2026): Free = Essencial, Premium = Avancado,
        # Premium + Estacao = Inteligencia.
        for antigo, novo in PLANOS_RENOMEADOS:
            if not conn.execute("SELECT 1 FROM planos WHERE lower(nome) = lower(?)", (novo,)).fetchone():
                conn.execute("UPDATE planos SET nome = ? WHERE lower(nome) = lower(?)", (novo, antigo))
        # Planos padrao (pedido do Alan, 31/10/2026) -- so' num banco ainda sem plano nenhum;
        # os pagos nascem fora de venda ate' o Master por o preco em Planos e Valores.
        if not conn.execute("SELECT 1 FROM planos").fetchone():
            for ordem, (nome, recursos, max_pontos, ativo) in enumerate(PLANOS_PADRAO, 1):
                conn.execute(
                    "INSERT INTO planos (nome, descricao, valor, ciclo, max_pontos, raio_km, recursos, ativo, ordem, preco_por_area)"
                    " VALUES (?, '', 0, 'MONTHLY', ?, 50, ?, ?, ?, ?)",
                    (nome, max_pontos, json.dumps(recursos), 1 if ativo else 0, ordem, 1 if nome == "Avançado" else 0),
                )
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('planos_padrao_feitos', '1')")
    # Cadastro direto (pedido do Alan, 31/10/2026): cada linha e' o registro
    # de uma conta criada em /solicitar-acesso (status 'cadastrado'), pra
    # tela "Novos cadastros" do Master. As colunas de codigo/token ficaram
    # do fluxo anterior (com codigo no WhatsApp e aprovacao), sem uso.
    for coluna in ("token TEXT", "codigo_hash TEXT", "codigo_expira TEXT", "codigo_enviado_em TEXT",
                   "codigo_tentativas INTEGER NOT NULL DEFAULT 0", "codigo_reenvios INTEGER NOT NULL DEFAULT 0",
                   "nome_completo TEXT", "perfil TEXT", "visto INTEGER NOT NULL DEFAULT 0",
                   # Grupo de culturas (cereais/hf/cana) e area que conta pro preco (08/11/2026)
                   "grupo_cultura TEXT", "area_preco_ha REAL",
                   # Nome do grupo economico, antes do nome de cada fazenda no relatorio (08/11/2026)
                   "grupo_economico TEXT"):
        try:
            conn.execute(f"ALTER TABLE solicitacoes_acesso ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass  # coluna ja existe
    # Relatorio por WhatsApp por plano (pedido do Alan, 08/11/2026) -- 1 vez so':
    # texto em todos; PDF so' no Premium e Premium + Estacao. Depois o Master muda na tela.
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'recursos_whatsapp_migrados'").fetchone():
        for row in conn.execute("SELECT id, nome, recursos FROM planos").fetchall():
            try:
                recursos = json.loads(row["recursos"] or "[]")
            except ValueError:
                recursos = []
            novos = ["whatsapp_texto"] + (["whatsapp_pdf"] if row["nome"].strip().lower().startswith(("premium", "avançado", "inteligência")) else [])
            recursos += [r for r in novos if r not in recursos]
            conn.execute("UPDATE planos SET recursos = ? WHERE id = ?", (json.dumps(recursos), row["id"]))
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('recursos_whatsapp_migrados', '1')")
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'recursos_graficos_migrados'").fetchone():
        # Graficos 7 + 5 dias nos Premium (pedido do Alan, 08/11/2026) -- 1x so'.
        for row in conn.execute("SELECT id, nome, recursos FROM planos").fetchall():
            try:
                recursos = json.loads(row["recursos"] or "[]")
            except ValueError:
                recursos = []
            if row["nome"].strip().lower().startswith(("premium", "avançado", "inteligência")) and "graficos_app" not in recursos:
                conn.execute("UPDATE planos SET recursos = ? WHERE id = ?", (json.dumps(recursos + ["graficos_app"]), row["id"]))
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('recursos_graficos_migrados', '1')")
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'recursos_esporos_numero_migrados'").fetchone():
        for row in conn.execute("SELECT id, nome, recursos FROM planos").fetchall():
            try:
                recursos = json.loads(row["recursos"] or "[]")
            except ValueError:
                recursos = []
            nome = row["nome"].strip().lower()
            if ((nome.startswith("premium") and "esta" in nome) or nome == "inteligência") and "esporos_numero" not in recursos:
                conn.execute("UPDATE planos SET recursos = ? WHERE id = ?", (json.dumps(recursos + ["esporos_numero"]), row["id"]))
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('recursos_esporos_numero_migrados', '1')")
    # Google Drive no lugar do WhatsApp (26/11/2026): todo plano que ja' existia comeca com os 3 arquivos;
    # o Master tira em Planos e Valores. So' uma vez.
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'recursos_drive_migrados'").fetchone():
        for row in conn.execute("SELECT id, recursos FROM planos").fetchall():
            try:
                recursos = json.loads(row["recursos"] or "[]")
            except ValueError:
                recursos = []
            novos = recursos + [r for r in RECURSOS_DRIVE if r not in recursos]
            if novos != recursos:
                conn.execute("UPDATE planos SET recursos = ? WHERE id = ?", (json.dumps(novos), row["id"]))
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('recursos_drive_migrados', '1')")
    # Free "sem prazo" de antes da regra dos 7 dias passa a valer 7 dias do
    # cadastro tambem (pedido do Alan, 08/11/2026).
    conn.execute(
        "UPDATE assinaturas SET cortesia_ate = date(substr(criado_em, 1, 10), '+7 days')"
        " WHERE cortesia_ate = '2999-12-31' AND criado_em IS NOT NULL AND plano_id IN"
        " (SELECT id FROM planos WHERE valor <= 0 AND COALESCE(preco_por_area, 0) = 0)"
    )
    # Tipo de cultura "Cana" virou "Outros" (pedido do Alan, 08/11/2026).
    conn.execute("UPDATE solicitacoes_acesso SET grupo_cultura = replace(grupo_cultura, 'cana', 'outros')"
                 " WHERE grupo_cultura LIKE '%cana%'")
    linha = conn.execute("SELECT value FROM app_settings WHERE key = 'grupos_culturas'").fetchone()
    if linha and '"cana"' in (linha["value"] or ""):
        conn.execute("UPDATE app_settings SET value = ? WHERE key = 'grupos_culturas'",
                     (linha["value"].replace('"cana"', '"outros"'),))
    try:
        conn.execute("ALTER TABLE users ADD COLUMN is_cliente INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    # "Ver dados a partir de" = data do cadastro pros clientes ja' existentes (pedido do Alan, 23/11/2026),
    # uma vez so': fazenda que nao vem da BioScout nao mostra historico de antes do cliente entrar. Cliente
    # com fazenda da BioScout ligada (vinculada e nao estimada) fica sem data.
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'dados_desde_clientes_feito'").fetchone():
        conn.execute(
            "UPDATE users SET dados_desde = (SELECT substr(a.criado_em, 1, 10) FROM assinaturas a WHERE a.user_id = users.id)"
            " WHERE is_cliente = 1 AND (dados_desde IS NULL OR dados_desde = '')"
            " AND NOT EXISTS (SELECT 1 FROM cliente_pontos p WHERE p.user_id = users.id AND p.vinculada = 1"
            "                 AND p.site_name IS NOT NULL"
            "                 AND p.site_name NOT IN (SELECT site_name FROM virtual_farms))")
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('dados_desde_clientes_feito', '1')")
    try:
        # Fazenda desativada (real ou virtual) para de aparecer em
        # qualquer tela (Painel, Mapa, Graficos, Recomendacoes, NDVI,
        # Envios) sem apagar nada -- so' continua visivel em Manejos
        # (aba Fazendas), onde o admin pode reativar. Existe pra fazenda
        # real sincronizada do CSV (`sync_sites` so' adiciona, nunca
        # remove), entao um DELETE nao resolveria sozinho.
        conn.execute("ALTER TABLE sites ADD COLUMN ativo INTEGER NOT NULL DEFAULT 1")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE whatsapp_schedule_horarios ADD COLUMN minuto_texto INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)
    try:
        conn.execute("ALTER TABLE whatsapp_schedule_horarios ADD COLUMN minuto_pdf INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # coluna ja existe (banco criado antes dessa versao)

    # farm_culturas mudou a chave primaria de (site_name) para (site_name,
    # safra) -- se o banco foi criado antes dessa versao, a tabela existe
    # com o esquema antigo (sem coluna "safra") e o CREATE TABLE IF NOT
    # EXISTS acima nao fez nada. Migra preservando os dados existentes como
    # "safra1" (a fazenda ja tinha uma cultura atual antes de existir a
    # 2a safra).
    farm_culturas_cols = [r[1] for r in conn.execute("PRAGMA table_info(farm_culturas)")]
    if "safra" not in farm_culturas_cols:
        conn.execute("ALTER TABLE farm_culturas RENAME TO farm_culturas_old")
        conn.execute(
            """
            CREATE TABLE farm_culturas (
                site_name TEXT NOT NULL,
                safra TEXT NOT NULL,
                cultura TEXT,
                updated_at TEXT,
                PRIMARY KEY (site_name, safra)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO farm_culturas (site_name, safra, cultura, updated_at)
            SELECT site_name, 'safra1', cultura, updated_at FROM farm_culturas_old
            """
        )
        conn.execute("DROP TABLE farm_culturas_old")

    # farm_aplicacoes trocou a coluna unica "fungicidas" por duas colunas
    # separadas (quimicos/biologicos, mesma separacao das outras grades) --
    # se o banco foi criado antes dessa versao, migra preservando o texto
    # antigo como "quimicos" (nao da pra saber automaticamente qual parte
    # era biologico, mas assim nao perde o que ja tinha sido digitado).
    farm_aplicacoes_cols = [r[1] for r in conn.execute("PRAGMA table_info(farm_aplicacoes)")]
    if "fungicidas" in farm_aplicacoes_cols:
        conn.execute("ALTER TABLE farm_aplicacoes RENAME TO farm_aplicacoes_old")
        conn.execute(
            """
            CREATE TABLE farm_aplicacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_name TEXT NOT NULL,
                safra TEXT NOT NULL,
                data_aplicacao TEXT,
                talhao TEXT,
                fungicidas_quimicos TEXT,
                fungicidas_biologicos TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO farm_aplicacoes (site_name, safra, data_aplicacao, talhao, fungicidas_quimicos)
            SELECT site_name, safra, data_aplicacao, talhao, fungicidas FROM farm_aplicacoes_old
            """
        )
        conn.execute("DROP TABLE farm_aplicacoes_old")

    # farm_ndvi_area guardava so' 1 contorno por fazenda (kml unico,
    # sobrescrito a cada salvamento) -- agora cada CAR anexado vira uma
    # linha propria em farm_ndvi_car (permite anexar varios CAR por
    # fazenda, cada um removivel independente; o NDVI gerado combina
    # TODOS os poligonos anexados, ver `pre_visualizar_ndvi` em app.py).
    # Se o banco foi criado antes dessa versao, farm_ndvi_area ainda tem
    # a coluna "kml" antiga -- migra o contorno existente como o
    # primeiro CAR de cada fazenda e reduz a tabela pro novo formato
    # (so' cache da ultima imagem gerada).
    farm_ndvi_area_cols = [r[1] for r in conn.execute("PRAGMA table_info(farm_ndvi_area)")]
    if "kml" in farm_ndvi_area_cols:
        conn.execute("ALTER TABLE farm_ndvi_area RENAME TO farm_ndvi_area_old")
        conn.execute(
            """
            CREATE TABLE farm_ndvi_area (
                site_name TEXT PRIMARY KEY,
                imagem BLOB,
                imagem_gerada_em TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO farm_ndvi_area (site_name, imagem, imagem_gerada_em)
            SELECT site_name, imagem, imagem_gerada_em FROM farm_ndvi_area_old
            """
        )
        conn.execute(
            """
            INSERT INTO farm_ndvi_car (site_name, nome, kml, criado_em)
            SELECT site_name, 'CAR 1', kml, atualizado_em FROM farm_ndvi_area_old
            WHERE kml IS NOT NULL AND kml != ''
            """
        )
        conn.execute("DROP TABLE farm_ndvi_area_old")

    if conn.execute("SELECT COUNT(*) c FROM culturas").fetchone()[0] == 0:
        for slot, nome in enumerate(data_reader.DEFAULT_CULTURAS):
            conn.execute("INSERT INTO culturas (slot, nome) VALUES (?, ?)", (slot, nome))
    # Slots 10/11 (12 culturas no total, eram 10) -- banco ja existente
    # (que ja tinha as 10 posicoes preenchidas antes, entao o bloco acima
    # nao roda de novo) so ganha as 2 posicoes novas, vazias, aqui.
    for slot in (10, 11):
        conn.execute("INSERT OR IGNORE INTO culturas (slot, nome) VALUES (?, '')", (slot,))

    if conn.execute("SELECT COUNT(*) c FROM doenca_cultura").fetchone()[0] == 0:
        for doenca_en, cultura in data_reader.DEFAULT_DOENCA_CULTURA.items():
            conn.execute(
                "INSERT INTO doenca_cultura (doenca_en, cultura) VALUES (?, ?)", (doenca_en, cultura)
            )

    if conn.execute("SELECT COUNT(*) c FROM paises_doenca_slots").fetchone()[0] == 0:
        # Nasce com os 12 paises ja cadastrados em `countries.py` (mesma
        # ordem do seletor de Pais das abas Fazendas/Mapa Interpolado),
        # mas a partir daqui vira texto livre editavel direto no
        # cabecalho da matriz Doencas x Pais (aba Doencas) -- igual
        # `culturas`/`doenca_cultura` -- pra poder cadastrar um pais fora
        # da America do Sul (fora do registro `countries.py`, que exige
        # fronteira/estacao de verdade) so' pra marcar doenca, se um dia
        # a OneAgro vender pra outro continente. Import local (nao no
        # topo do arquivo) so' pra esse seed pontual -- ver nota em
        # `bloquear_cultura_nova_em_todos_quimicos` sobre o mesmo padrao.
        import countries as _countries
        nomes_iniciais = [info["nome"] for info in _countries.COUNTRIES.values()]
        for slot, nome in enumerate(nomes_iniciais):
            conn.execute("INSERT INTO paises_doenca_slots (slot, nome) VALUES (?, ?)", (slot, nome))
        # `doenca_pais.country_code` guardava o CODIGO ISO (ex. 'BR') ate
        # aqui -- migra pro NOME (ex. 'Brasil') pra bater com o novo
        # esquema por texto livre (mesma chave que a UI agora usa).
        codigo_para_nome = {code: info["nome"] for code, info in _countries.COUNTRIES.items()}
        for codigo, nome in codigo_para_nome.items():
            conn.execute(
                "UPDATE OR IGNORE doenca_pais SET country_code = ? WHERE country_code = ?", (nome, codigo)
            )
            conn.execute("DELETE FROM doenca_pais WHERE country_code = ?", (codigo,))

    # Ponto "so clima" criado antes do padrao de nome dedicado
    # ('{nome} - Clima - OneAgro') ainda esta com o nome antigo (mesmo
    # padrao do ponto de doenca, '"{nome}" - OneAgro') -- corrige uma
    # vez so' aqui, com a mesma propagacao de rename do
    # `update_virtual_farm`, pra nao depender de alguem reabrir e salvar
    # o ponto na mao pra ele migrar.
    _criar_tabelas_fito(conn)  # o rename abaixo tambem passa pelas tabelas fito_*
    for row in conn.execute("SELECT site_name, nome FROM virtual_farms WHERE tipo = 'clima'").fetchall():
        esperado = _virtual_farm_site_name(row["nome"], "clima")
        if row["site_name"] != esperado:
            conn.execute(
                "UPDATE virtual_farms SET site_name=? WHERE site_name=?", (esperado, row["site_name"])
            )
            for tabela in _VIRTUAL_FARM_RENAME_TABLES:
                conn.execute(f"UPDATE {tabela} SET site_name=? WHERE site_name=?", (esperado, row["site_name"]))

    # `countries.estacoes_mais_proximas_global` tinha um bug real: fazenda
    # do Chile sem nenhuma estacao DMC disponivel (credencial
    # METEOCHILE_USUARIO/TOKEN nao configurada -> catalogo DMC sempre
    # vazio) acabava herdando a estacao INMET (Brasil) mais proxima
    # mesmo assim -- ja aconteceu de verdade com uma estacao a mais de
    # 1500km de distancia (Uruguaiana-RS). Limpa aqui qualquer
    # combinacao BR<->CL ja gravada por esse bug -- Brasil e Chile NUNCA
    # fazem fronteira entre si (Argentina/Bolivia ficam no meio), entao
    # essa combinacao especifica NUNCA e' uma escolha legitima de
    # "estacao de pais vizinho" (ao contrario de BR/UY ou BR/AR, que sao
    # fronteira de verdade) -- seguro rodar em toda subida, nunca vai
    # apagar uma escolha genuina. Limpa a linha inteira (nao so' zera o
    # codigo) pra `app._auto_detectar_estacoes_novas` tentar de novo com
    # a correcao (ou deixar em "coordenada propria" se nao achar nada
    # dentro da distancia maxima agora).
    site_countries_atual = {
        r["site_name"]: r["country_code"] for r in conn.execute("SELECT site_name, country_code FROM site_country_overrides")
    }
    for row in conn.execute(
        "SELECT site_name, country_code FROM weather_station_overrides WHERE estacao_codigo != ''"
    ).fetchall():
        pais_fazenda = site_countries_atual.get(row["site_name"], "BR")
        if {row["country_code"], pais_fazenda} == {"BR", "CL"}:
            conn.execute("DELETE FROM weather_station_overrides WHERE site_name = ?", (row["site_name"],))

    try:
        _migrar_estoque_rapido_para_folha(conn)
    except Exception:
        # Nunca impede o app de subir por causa disso -- na pior das
        # hipoteses a grade "Produtos Fazenda" da aba Manejo fica vazia
        # ate' a proxima subida (o dado antigo continua no banco,
        # so' nao migrado ainda).
        pass

    try:
        _backfill_catalogos(conn)
    except Exception:
        # Nunca impede o app de subir por causa disso -- na pior das
        # hipoteses o catalogo so' fica vazio ate' o proximo save de
        # cada tela (que alimenta o catalogo normalmente de qualquer
        # jeito, ver _catalogar_produto/_catalogar_variedade).
        pass

    try:
        _sugerir_horarios_fazendas_existentes(conn)
    except Exception:
        # Nunca impede o app de subir por causa disso -- na pior das
        # hipoteses a fazenda continua sem horario sugerido ate' a
        # proxima subida (ou ate' o usuario configurar a mao).
        pass

    try:
        _limpar_falsas_falhas_sem_destinatario(conn)
    except Exception:
        pass

    _criar_tabelas_fito(conn)
    _semear_modelos_fito(conn)
    _semear_regras_alerta(conn)

    conn.commit()
    conn.close()


def _limpar_falsas_falhas_sem_destinatario(conn):
    """Apaga do historico (`whatsapp_envio_log`) as linhas antigas de
    "falha" que na verdade eram so' "fazenda sem ninguem cadastrado pra
    receber" -- registradas por engano como falha ANTES desse
    comportamento ser corrigido (`app._send_site_whatsapp` parou de
    chamar `log_whatsapp_envio` nesse caso). Idempotente: depois da
    primeira limpeza nao sobra nenhuma linha desse padrao pra apagar de
    novo (nenhuma nova e' criada). So' apaga pelo padrao exato da
    mensagem antiga (destinatario/telefone NULOS, ok=0), nunca uma falha
    de envio de verdade."""
    conn.execute(
        "DELETE FROM whatsapp_envio_log WHERE destinatario IS NULL AND telefone IS NULL "
        "AND ok = 0 AND mensagem LIKE 'Nenhum usuario marcado pra receber relatorio%'"
    )


def _migrar_estoque_rapido_para_folha(conn):
    """A grade "Produtos Fazenda" da aba Manejo (Recomendacoes) tinha seu
    proprio momento "geral" (`MOMENTO_ESTOQUE_RAPIDO`), duplicando a
    secao Folha da aba Fazendas -- unificado num so lugar (usuario nao
    precisa mais digitar o mesmo produto duas vezes, e a caixa de Manejo
    agora E' a propria secao Folha, editavel dali tambem). Qualquer
    linha ja salva em "geral" passa a fazer parte da Folha da mesma
    fazenda/safra/tipo. Idempotente -- depois da primeira migracao nao
    sobra nenhuma linha "geral" pra mover de novo. Roda na MESMA
    conexao/transacao de init_db (nao abre/commita sozinha)."""
    conn.execute(
        "UPDATE farm_produtos SET momento = 'folha' WHERE momento = ?",
        (MOMENTO_ESTOQUE_RAPIDO,),
    )


def _backfill_catalogos(conn):
    """Preenche catalogo_produtos/catalogo_variedades com tudo que ja
    foi salvo em Produtos/Aplicacoes/Plantio ANTES desses catalogos
    existirem -- roda em toda subida (custo irrelevante, tabelas
    pequenas, so' um INSERT...ON CONFLICT por linha ja existente) pra
    garantir que nada precisa ser redigitado so' pra "ensinar" o
    catalogo. Le direto da MESMA conexao/transacao de init_db (nao abre
    conexao propria -- get_all_farm_* abrem a sua, o que funcionaria
    igual gracas ao WAL, mas ler direto daqui evita qualquer duvida
    sobre 2 conexoes se cruzando no meio de uma migracao)."""
    for row in conn.execute("SELECT site_name, safra, momento, tipo, nome, ingrediente_ativo FROM farm_produtos"):
        if row["momento"] not in MOMENTOS:
            continue
        _catalogar_produto(conn, row["tipo"], row["nome"], row["ingrediente_ativo"])
    for row in conn.execute("SELECT fungicidas_quimicos, fungicidas_biologicos FROM farm_aplicacoes"):
        _catalogar_produto(conn, "quimico", row["fungicidas_quimicos"], "")
        _catalogar_produto(conn, "biologico", row["fungicidas_biologicos"], "")
    for row in conn.execute("SELECT variedade FROM farm_plantio"):
        _catalogar_variedade(conn, row["variedade"])


def get_setting(key, default=None):
    conn = get_db()
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def get_user_prefs(user_id):
    """Personalizacoes de tela do usuario (filtros dos Graficos, fazendas
    abertas nas Recomendacoes...) -- {chave: valor ja decodificado do
    JSON}. Ficam na conta, valem em qualquer aparelho."""
    conn = get_db()
    rows = conn.execute("SELECT chave, valor FROM user_prefs WHERE user_id = ?", (user_id,)).fetchall()
    conn.close()
    prefs = {}
    for r in rows:
        try:
            prefs[r["chave"]] = json.loads(r["valor"])
        except (TypeError, ValueError):
            continue
    return prefs


def set_user_pref(user_id, chave, valor):
    conn = get_db()
    conn.execute(
        """
        INSERT INTO user_prefs (user_id, chave, valor) VALUES (?, ?, ?)
        ON CONFLICT(user_id, chave) DO UPDATE SET valor = excluded.valor
        """,
        (user_id, chave, json.dumps(valor)),
    )
    conn.commit()
    conn.close()


_NDVI_NUVENS_KEY = "ndvi_nuvens_por_fazenda"


def get_ndvi_nuvens():
    """% maximo de nuvens escolhido em cada fazenda na aba NDVI (pedido do Alan, 13/11/2026) -- {site: int}."""
    try:
        dados = json.loads(get_setting(_NDVI_NUVENS_KEY) or "{}")
        return {k: int(v) for k, v in dados.items()} if isinstance(dados, dict) else {}
    except (TypeError, ValueError):
        return {}


def set_ndvi_nuvens(site_name, pct):
    """Grava o limite de nuvens da fazenda (None = volta ao padrao)."""
    dados = get_ndvi_nuvens()
    if pct is None:
        dados.pop(site_name, None)
    else:
        dados[site_name] = int(pct)
    set_setting(_NDVI_NUVENS_KEY, json.dumps(dados))


_NDVI_OCULTAS_KEY = "ndvi_fazendas_ocultas"


def get_ndvi_ocultas():
    """Fazendas tiradas da aba NDVI (botao "Excluir da aba NDVI") -- so'
    some daquela aba, a fazenda e os dados dela continuam."""
    try:
        return set(json.loads(get_setting(_NDVI_OCULTAS_KEY) or "[]"))
    except ValueError:
        return set()


def set_setting(key, value):
    conn = get_db()
    conn.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )
    conn.commit()
    conn.close()


_WHATSAPP_SEND_HOUR_KEY = "whatsapp_send_hour"
_WHATSAPP_SEND_HOUR_DEFAULT = "7"


def get_whatsapp_send_hour():
    """Hora do dia (0-23, como string) em que o envio agendado roda --
    relatorio (texto/PDF) e NDVI agendado usam o MESMO horario (ver
    `app._whatsapp_scheduler_loop`). Editavel na aba WhatsApp (admin);
    "7" e' o valor de sempre, mantido como default pra quem nunca mexeu
    nessa configuracao."""
    valor = get_setting(_WHATSAPP_SEND_HOUR_KEY, _WHATSAPP_SEND_HOUR_DEFAULT)
    try:
        hora = int(valor)
    except (TypeError, ValueError):
        return int(_WHATSAPP_SEND_HOUR_DEFAULT)
    return hora if 0 <= hora <= 23 else int(_WHATSAPP_SEND_HOUR_DEFAULT)


def get_all_whatsapp_schedule_horarios():
    """{site_name: {"texto": hora, "texto_min": minuto, "pdf": hora,
    "pdf_min": minuto}} -- horario individual por fazenda do envio
    agendado de relatorio (texto e PDF podem ter horarios diferentes
    entre si, cada um do seu jeito -- pedido explicito do usuario, pra
    poder espalhar os envios ao longo do dia em vez de todas as
    fazendas mandarem no mesmo horario -- os minutos deixam espalhar
    ainda mais fino, sem depender so' da hora cheia). So' tem linha pra
    fazenda que ja teve o horario customizado alguma vez --
    `get_whatsapp_schedule_horarios` cobre o default pra quem nunca
    mexeu."""
    conn = get_db()
    rows = conn.execute(
        "SELECT site_name, hora_texto, minuto_texto, hora_pdf, minuto_pdf FROM whatsapp_schedule_horarios"
    ).fetchall()
    conn.close()
    return {
        r["site_name"]: {
            "texto": r["hora_texto"], "texto_min": r["minuto_texto"],
            "pdf": r["hora_pdf"], "pdf_min": r["minuto_pdf"],
        }
        for r in rows
    }


def get_whatsapp_schedule_horarios(site_name):
    """Horario (hora 0-23, minuto 0-59) do envio agendado de texto/PDF
    dessa fazenda -- `get_whatsapp_send_hour()` (default global, sempre
    no minuto 0) pra quem nunca customizou, ver
    `get_all_whatsapp_schedule_horarios`."""
    default = get_whatsapp_send_hour()
    conn = get_db()
    row = conn.execute(
        "SELECT hora_texto, minuto_texto, hora_pdf, minuto_pdf FROM whatsapp_schedule_horarios WHERE site_name = ?",
        (site_name,),
    ).fetchone()
    conn.close()
    if not row:
        return {"texto": default, "texto_min": 0, "pdf": default, "pdf_min": 0}
    return {
        "texto": row["hora_texto"], "texto_min": row["minuto_texto"],
        "pdf": row["hora_pdf"], "pdf_min": row["minuto_pdf"],
    }


def set_whatsapp_schedule_hora(site_name, tipo, hora, minuto=0):
    """Atualiza SO' o horario (hora + minuto) de um tipo (`tipo` =
    'texto' ou 'pdf') pra essa fazenda, sem mexer no outro -- os dois
    campos ficam em telas/forms separados (aba Fazendas), entao salvar
    um nao pode sobrescrever o outro com o default. Cria a linha com o
    default global (`get_whatsapp_send_hour()`, minuto 0) no campo
    ainda nao customizado, se for a primeira vez que essa fazenda tem
    qualquer horario customizado."""
    coluna_hora = "hora_texto" if tipo == "texto" else "hora_pdf"
    coluna_minuto = "minuto_texto" if tipo == "texto" else "minuto_pdf"
    default = get_whatsapp_send_hour()
    conn = get_db()
    conn.execute(
        f"""
        INSERT INTO whatsapp_schedule_horarios (site_name, hora_texto, minuto_texto, hora_pdf, minuto_pdf)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(site_name) DO UPDATE SET {coluna_hora} = excluded.{coluna_hora}, {coluna_minuto} = excluded.{coluna_minuto}
        """,
        (
            site_name,
            hora if tipo == "texto" else default, minuto if tipo == "texto" else 0,
            hora if tipo == "pdf" else default, minuto if tipo == "pdf" else 0,
        ),
    )
    conn.commit()
    conn.close()


def get_all_whatsapp_days():
    conn = get_db()
    rows = conn.execute("SELECT site_name, weekday FROM whatsapp_schedule").fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["site_name"], set()).add(r["weekday"])
    return result


def set_whatsapp_days(site_name, weekdays):
    """Substitui os dias agendados (envio do TEXTO) para a fazenda pelo
    conjunto informado (0=Segunda ... 6=Domingo)."""
    conn = get_db()
    conn.execute("DELETE FROM whatsapp_schedule WHERE site_name = ?", (site_name,))
    for wd in weekdays:
        conn.execute(
            "INSERT INTO whatsapp_schedule (site_name, weekday) VALUES (?, ?)", (site_name, wd)
        )
    conn.commit()
    conn.close()


def get_all_whatsapp_days_pdf():
    conn = get_db()
    rows = conn.execute("SELECT site_name, weekday FROM whatsapp_schedule_pdf").fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["site_name"], set()).add(r["weekday"])
    return result


def set_whatsapp_days_pdf(site_name, weekdays):
    """Substitui os dias agendados (envio do PDF) para a fazenda pelo
    conjunto informado (0=Segunda ... 6=Domingo) -- independente dos dias
    do texto (`set_whatsapp_days`), pra poder mandar cada formato em dias
    diferentes da semana."""
    conn = get_db()
    conn.execute("DELETE FROM whatsapp_schedule_pdf WHERE site_name = ?", (site_name,))
    for wd in weekdays:
        conn.execute(
            "INSERT INTO whatsapp_schedule_pdf (site_name, weekday) VALUES (?, ?)", (site_name, wd)
        )
    conn.commit()
    conn.close()


def atualizar_status_meta(wamid, status, erro=None):
    """Aviso do webhook da Meta (pedido do Alan, 13/11/2026): marca a linha do historico cujo texto
    tem o id da mensagem -- sent/delivered/read/failed. Devolve quantas linhas mudou."""
    rotulos = {"sent": "enviado", "delivered": "entregue", "read": "lido", "failed": "falhou"}
    texto = rotulos.get(status, status) + (f" ({erro})" if erro else "")
    conn = get_db()
    cur = conn.execute(
        "UPDATE whatsapp_envio_log SET status_meta = ?, ok = CASE WHEN ? = 'failed' THEN 0 ELSE ok END WHERE mensagem LIKE ?",
        (texto, status, f"%[{wamid}]%"),
    )
    conn.commit()
    conn.close()
    return cur.rowcount


def registrar_whatsapp_recebida(telefone, nome, texto):
    """Mensagem que um cliente mandou pro numero da API oficial (webhook da Meta)."""
    conn = get_db()
    conn.execute("INSERT INTO whatsapp_recebidas (telefone, nome, texto, criado_em) VALUES (?, ?, ?, ?)",
                 (telefone, nome, texto, _agora_cuiaba()))
    conn.commit()
    conn.close()


def whatsapp_recebidas(limite=30):
    conn = get_db()
    rows = conn.execute("SELECT * FROM whatsapp_recebidas ORDER BY id DESC LIMIT ?", (limite,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def log_whatsapp_envio(site_name, destinatario, telefone, ok, mensagem):
    """Registra uma tentativa de envio (uma linha por numero, ou uma
    linha so' com destinatario/telefone None quando o envio nem chegou
    a tentar -- fazenda bloqueada por dado velho ou sem ninguem
    cadastrado pra receber) -- usado pela tela de Relatorios."""
    conn = get_db()
    conn.execute(
        "INSERT INTO whatsapp_envio_log (site_name, destinatario, telefone, ok, mensagem, criado_em) VALUES (?, ?, ?, ?, ?, ?)",
        (site_name, destinatario, telefone, 1 if ok else 0, mensagem, _agora_cuiaba()),
    )
    conn.commit()
    conn.close()


# Status do historico de envios (quadro da tela Gerenciar WhatsApp; pedido do Alan, 13/11/2026).
STATUS_ENVIO = {
    "enviado": ("Enviado", "ok = 1 AND (status_meta IS NULL OR (status_meta NOT LIKE 'entregue%' AND status_meta NOT LIKE 'lido%'))"),
    "entregue": ("Entregue", "ok = 1 AND status_meta LIKE 'entregue%'"),
    "lido": ("Lido", "ok = 1 AND status_meta LIKE 'lido%'"),
    "falhou": ("Falhou", "ok = 0"),
}


def contar_status_envio(site_name=None):
    """{status: quantidade} de TODO o historico (ou so' de uma fazenda)."""
    conn = get_db()
    contagem = {}
    for chave, (_rotulo, cond) in STATUS_ENVIO.items():
        sql = f"SELECT COUNT(*) FROM whatsapp_envio_log WHERE {cond}" + (" AND site_name = ?" if site_name else "")
        contagem[chave] = conn.execute(sql, (site_name,) if site_name else ()).fetchone()[0]
    conn.close()
    return contagem


def limpar_status_envio(status, site_name=None):
    """Apaga do historico as linhas dos status escolhidos (todas as datas). So' o historico -- o
    "ja' enviado hoje" do agendador fica em outro lugar. Devolve quantas linhas saiu."""
    conds = [STATUS_ENVIO[s][1] for s in status if s in STATUS_ENVIO]
    if not conds:
        return 0
    sql = "DELETE FROM whatsapp_envio_log WHERE (" + " OR ".join(f"({c})" for c in conds) + ")"
    params = ()
    if site_name:
        sql += " AND site_name = ?"
        params = (site_name,)
    conn = get_db()
    cur = conn.execute(sql, params)
    conn.commit()
    conn.close()
    return cur.rowcount


def get_whatsapp_envio_log(site_name=None, apenas_falhas=False, dias=None, limit=300):
    """Historico de envios, mais recente primeiro. `site_name` filtra por
    uma fazenda; `apenas_falhas` mostra so as tentativas que nao deram
    certo; `dias` (quando informado) limita ao que foi tentado nos
    ultimos N dias (pedido explicito do usuario pra tela "Exportar" --
    o corte e' calculado em Python a partir do UTC real, mesmo horario
    de Cuiaba usado por `_agora_cuiaba`/gravado em `criado_em`, NUNCA
    via `datetime('now', ...)` do proprio SQLite, que devolveria UTC e
    ficaria 4h fora do corte pretendido)."""
    conn = get_db()
    condicoes, params = [], []
    if site_name:
        condicoes.append("site_name = ?")
        params.append(site_name)
    if apenas_falhas:
        condicoes.append("ok = 0")
    if dias:
        corte = (datetime.now(timezone.utc) - timedelta(hours=4) - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
        condicoes.append("criado_em >= ?")
        params.append(corte)
    where = f"WHERE {' AND '.join(condicoes)}" if condicoes else ""
    params.append(limit)
    rows = conn.execute(
        f"SELECT site_name, destinatario, telefone, ok, mensagem, criado_em, status_meta "
        f"FROM whatsapp_envio_log {where} ORDER BY criado_em DESC, id DESC LIMIT ?",
        params,
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


_DISEASE_INFO_COLUMNS = (
    "display_name_en, nome_pt, nome_cientifico, "
    "germ_temp_min, germ_temp_max, germ_ur_min, germ_molhamento_horas, germ_agua_livre_inibe"
)


def _disease_info_row_to_dict(r):
    return {
        "nome_pt": r["nome_pt"],
        "nome_cientifico": r["nome_cientifico"] or "",
        "germ_temp_min": r["germ_temp_min"],
        "germ_temp_max": r["germ_temp_max"],
        "germ_ur_min": r["germ_ur_min"],
        "germ_molhamento_horas": r["germ_molhamento_horas"],
        "germ_agua_livre_inibe": bool(r["germ_agua_livre_inibe"]),
    }


@_cache_requisicao
def get_all_disease_translations():
    """chave: display_name_en -> {nome_pt, nome_cientifico, germ_temp_min,
    germ_temp_max, germ_ur_min, germ_molhamento_horas, germ_agua_livre_inibe}
    -- os campos editaveis na aba Doencas, pra quem monta os cartoes de
    alerta (Painel/Mapa/Manejo) usar o que foi editado ali em vez do valor
    cru que vem da leitura do BioScout (ver `data_reader.get_dashboard_data`,
    que so cai pro valor cru quando nao ha nome cientifico salvo). Os
    campos germ_* sao a UNICA fonte dos dados de germinacao -- alimentam a
    luz de risco (verde/amarelo/vermelho) E o texto exibido na aba Manejo,
    gerado a partir deles (ver `_formatar_condicoes_germinacao` e
    `_calc_risco_germinacao` em app.py) -- assim o texto nunca fica
    dessincronizado do que a luz realmente calcula."""
    conn = get_db()
    rows = conn.execute(f"SELECT {_DISEASE_INFO_COLUMNS} FROM disease_translations").fetchall()
    conn.close()
    return {r["display_name_en"]: _disease_info_row_to_dict(r) for r in rows}


def doencas_criadas_em():
    """{display_name_en: criado_em} -- so' as que ja' entraram com a data."""
    conn = get_db()
    rows = conn.execute("SELECT display_name_en, criado_em FROM disease_translations WHERE criado_em IS NOT NULL").fetchall()
    conn.close()
    return {r["display_name_en"]: r["criado_em"] for r in rows}


def get_all_disease_info():
    """Mesmo dado de `get_all_disease_translations` -- usado pela tela de
    admin Doencas (mostra e deixa editar todas as colunas)."""
    conn = get_db()
    rows = conn.execute(f"SELECT {_DISEASE_INFO_COLUMNS} FROM disease_translations").fetchall()
    conn.close()
    return {r["display_name_en"]: _disease_info_row_to_dict(r) for r in rows}


def ensure_disease_translations(display_names, default_map, scientific_map=None):
    """Garante que toda doenca em display_names tenha uma linha na tabela --
    doencas novas (que o BioScout ainda nao tinha reportado) entram com o
    valor padrao (do DOENCA_MAP ou o proprio nome em ingles) e, se
    disponivel, o nome cientifico que o BioScout ja manda nos dados --
    prontas para serem revisadas na tela de admin. Doencas ja cadastradas
    que ainda nao tem nome cientifico salvo sao preenchidas automaticamente
    se um nome cientifico aparecer nos dados agora (sem sobrescrever uma
    edicao manual ja feita)."""
    scientific_map = scientific_map or {}
    conn = get_db()
    existing = {
        r["display_name_en"]: r["nome_cientifico"]
        for r in conn.execute("SELECT display_name_en, nome_cientifico FROM disease_translations")
    }
    for name in display_names:
        if name not in existing:
            conn.execute(
                "INSERT INTO disease_translations (display_name_en, nome_pt, nome_cientifico, criado_em) VALUES (?, ?, ?, ?)",
                (name, default_map.get(name, name), scientific_map.get(name, ""), _agora_cuiaba()),
            )
        elif not existing[name] and scientific_map.get(name):
            conn.execute(
                "UPDATE disease_translations SET nome_cientifico = ? WHERE display_name_en = ?",
                (scientific_map[name], name),
            )
    # Doenca que entrou com o nome em ingles e depois ganhou traducao no
    # DOENCA_MAP passa pro nome em portugues (nunca troca nome editado nem
    # repete o nome de outra doenca) -- pedido do Alan, 11/11/2026.
    linhas = conn.execute("SELECT display_name_en, nome_pt, nome_cientifico, nome_editado FROM disease_translations").fetchall()
    usados = {(r["nome_pt"] or "").lower() for r in linhas}
    for r in linhas:
        novo = default_map.get(r["display_name_en"])
        if novo and not r["nome_editado"] and r["nome_pt"] == r["display_name_en"] and novo.lower() not in usados:
            conn.execute("UPDATE disease_translations SET nome_pt = ? WHERE display_name_en = ?", (novo, r["display_name_en"]))
            usados.add(novo.lower())
        cient = r["nome_cientifico"] or ""
        if " - " in cient and scientific_map.get(r["display_name_en"]) and scientific_map[r["display_name_en"]] != cient \
                and cient.split(" - ")[0] == scientific_map[r["display_name_en"]].split(" - ")[0]:
            conn.execute("UPDATE disease_translations SET nome_cientifico = ? WHERE display_name_en = ?",
                         (scientific_map[r["display_name_en"]], r["display_name_en"]))
    conn.commit()
    conn.close()


def merge_duplicate_disease_translations(canonico_por_atual):
    """canonico_por_atual: display_name_en atual (qualquer grafia ja
    vista, ver `data_reader.nome_canonico_para`) -> grafia canonica que
    deveria valer daqui pra frente. Antes de `data_reader` normalizar a
    capitalizacao do `displayName` do BioScout, a mesma doenca podia
    virar mais de uma linha em disease_translations (ex.: "Grey Mould" x
    "Grey mould", confirmado na pratica -- uma fazenda do Brasil, outra
    do Chile, mesmo fungo). Essa funcao junta essas linhas na canonica --
    preserva nome cientifico/germinacao ja preenchido de QUALQUER uma
    das duplicatas (nunca descarta dado, mesma logica de
    `aplicar_pesquisa_germinacao` em app.py) e remapeia
    doenca_cultura/fungicida_* pra' apontar pra' canonica -- e apaga a(s)
    linha(s) sobrando. Chamada toda vez que a aba Doencas carrega
    (`_load_translations` em app.py); barata quando nao ha' nada pra'
    juntar, se auto-cura sozinha sem precisar de migracao manual."""
    conn = get_db()
    rows = conn.execute(f"SELECT {_DISEASE_INFO_COLUMNS}, nome_editado FROM disease_translations").fetchall()
    por_atual = {r["display_name_en"]: dict(r) for r in rows}

    grupos = {}
    for atual in por_atual:
        canonico = canonico_por_atual.get(atual, atual)
        grupos.setdefault(canonico, []).append(atual)

    for canonico, variantes in grupos.items():
        sobras = [v for v in variantes if v != canonico]
        if not sobras:
            continue  # essa doenca nao tem duplicata -- nada a fazer
        if canonico not in por_atual:
            # a propria grafia canonica nunca virou linha (todas as
            # leituras ja vistas usaram outra grafia) -- promove a
            # primeira sobra pra virar a linha canonica em vez de so
            # apagar tudo.
            promovida, *sobras = sobras
            conn.execute(
                "UPDATE disease_translations SET display_name_en = ? WHERE display_name_en = ?",
                (canonico, promovida),
            )
            por_atual[canonico] = por_atual.pop(promovida)
            if not sobras:
                conn.commit()
                continue
        base = por_atual[canonico]
        grafias = {v.lower() for v in variantes} | {canonico.lower()}
        for sobra in sobras:
            dup = por_atual[sobra]
            # Nome digitado no site nunca se perde na juncao (pedido do Alan, 12/11/2026):
            # se a que fica ainda tem o nome em ingles e a outra foi renomeada, vale o renomeado.
            # Nome editado a mao (mesmo que seja o proprio nome em ingles) sempre ganha (13/11/2026).
            if dup.get("nome_editado") and not base.get("nome_editado") and dup.get("nome_pt"):
                base["nome_pt"], base["nome_editado"] = dup["nome_pt"], 1
            elif not base.get("nome_editado") and (base.get("nome_pt") or "").lower() in grafias \
                    and dup.get("nome_pt") and dup["nome_pt"].lower() not in grafias:
                base["nome_pt"] = dup["nome_pt"]
            if not base.get("nome_cientifico") and dup.get("nome_cientifico"):
                base["nome_cientifico"] = dup["nome_cientifico"]
            for campo in ("germ_temp_min", "germ_temp_max", "germ_ur_min", "germ_molhamento_horas"):
                if base.get(campo) is None and dup.get(campo) is not None:
                    base[campo] = dup[campo]
            for tabela, coluna in (
                ("doenca_cultura", "doenca_en"), ("doenca_pais", "doenca_en"), ("fungicida_overrides", "doenca"),
                ("fungicida_ordem", "doenca"), ("fungicida_registro_bloqueado", "doenca"),
        ("fungicida_nota_doenca", "doenca"), ("fungicida_importado_item", "doenca"), ("fungicida_monitoramento", "doenca"),
        ("fito_modelo_doenca", "doenca_en"), ("fito_inoculo_diario", "doenca_en"),
        ("fito_evento_infeccao", "doenca_en"), ("fito_indice_diario", "doenca_en"), ("fito_previsao_diaria", "doenca_en"), ("fito_acerto_resumo", "doenca_en"), ("fito_registro_campo", "doenca_en"), ("fito_alerta", "doenca_en"),
            ):
                if tabela == "fito_modelo_doenca":
                    _fito_modelo_fica_no_destino(conn, sobra, canonico)
                # OR IGNORE: se a canonica ja tiver uma linha com a mesma
                # chave (tipo/idx/etc), mantem a dela -- o DELETE logo
                # abaixo limpa o que sobrar da duplicata sem colidir.
                conn.execute(f"UPDATE OR IGNORE {tabela} SET {coluna} = ? WHERE {coluna} = ?", (canonico, sobra))
                conn.execute(f"DELETE FROM {tabela} WHERE {coluna} = ?", (sobra,))
            conn.execute("DELETE FROM disease_translations WHERE display_name_en = ?", (sobra,))
        conn.execute(
            """
            UPDATE disease_translations
            SET nome_pt = ?, nome_cientifico = ?, germ_temp_min = ?, germ_temp_max = ?, germ_ur_min = ?, germ_molhamento_horas = ?,
                nome_editado = ?
            WHERE display_name_en = ?
            """,
            (
                base.get("nome_pt") or canonico, base.get("nome_cientifico"), base.get("germ_temp_min"),
                base.get("germ_temp_max"), base.get("germ_ur_min"), base.get("germ_molhamento_horas"),
                1 if base.get("nome_editado") else 0, canonico,
            ),
        )
    conn.commit()
    conn.close()


# Doenca cadastrada a mao na aba Doencas (nao vem do BioScout) -- so' pro
# risco de infeccao pelo clima nos relatorios. Chave com prefixo proprio
# pra nunca colidir com um displayName do BioScout.
MANUAL_DISEASE_PREFIX = "manual:"


def doencas_nome_editado():
    """display_name_en das doencas com nome trocado a mao em Doencas/Culturas."""
    conn = get_db()
    rows = conn.execute("SELECT display_name_en FROM disease_translations WHERE nome_editado = 1").fetchall()
    conn.close()
    return {r["display_name_en"] for r in rows}


def is_manual_disease(display_name_en):
    return display_name_en.startswith(MANUAL_DISEASE_PREFIX)


def add_manual_disease(nome_pt):
    """Cria a doenca manual (linha em disease_translations com chave
    `manual:<nome>`) e devolve a chave -- germinacao, nome cientifico,
    culturas e paises sao preenchidos depois na propria aba Doencas."""
    base = MANUAL_DISEASE_PREFIX + "".join(
        ch if ch.isalnum() else "-" for ch in unicodedata.normalize("NFKD", nome_pt.lower()) if not unicodedata.combining(ch)
    ).strip("-")
    conn = get_db()
    existentes = {r[0] for r in conn.execute("SELECT display_name_en FROM disease_translations")}
    chave, n = base, 2
    while chave in existentes:
        chave, n = f"{base}-{n}", n + 1
    conn.execute(
        "INSERT INTO disease_translations (display_name_en, nome_pt, nome_cientifico, criado_em) VALUES (?, ?, '', ?)",
        (chave, nome_pt, _agora_cuiaba()),
    )
    conn.commit()
    conn.close()
    return chave


def delete_disease_translation(display_name_en):
    """Apaga a doenca (linha em disease_translations) e toda config
    dependente (doenca_cultura, fungicida_overrides/ordem/registro_bloqueado)
    -- usado pra excluir manualmente uma entrada duplicada (mesmo fungo,
    nome de exibicao diferente) que o merge automatico (so' pega grafias
    identicas exceto maiusculas/minusculas, ver
    `merge_duplicate_disease_translations`) nao junta sozinho -- decisao
    do admin de que duas entradas sao a mesma doenca. Se o BioScout
    continuar reportando essa mesma display_name_en depois, ela volta a
    aparecer (linha nova, em branco) no proximo sync -- e' uma exclusao
    pontual, nao um bloqueio permanente."""
    conn = get_db()
    for tabela, coluna in (
        ("doenca_cultura", "doenca_en"), ("doenca_pais", "doenca_en"), ("fungicida_overrides", "doenca"),
        ("fungicida_ordem", "doenca"), ("fungicida_registro_bloqueado", "doenca"),
        ("fungicida_nota_doenca", "doenca"), ("fungicida_importado_item", "doenca"), ("fungicida_monitoramento", "doenca"),
        ("fito_modelo_doenca", "doenca_en"), ("fito_inoculo_diario", "doenca_en"),
        ("fito_evento_infeccao", "doenca_en"), ("fito_indice_diario", "doenca_en"), ("fito_previsao_diaria", "doenca_en"), ("fito_acerto_resumo", "doenca_en"), ("fito_registro_campo", "doenca_en"), ("fito_alerta", "doenca_en"),
    ):
        conn.execute(f"DELETE FROM {tabela} WHERE {coluna} = ?", (display_name_en,))
    conn.execute("DELETE FROM disease_translations WHERE display_name_en = ?", (display_name_en,))
    conn.commit()
    conn.close()


def save_disease_translation(display_name_en, nome_pt, nome_cientifico=""):
    conn = get_db()
    # Renomear a doenca (aba Doencas/Culturas) leva junto as anotacoes por
    # fazenda, que sao guardadas pelo nome em portugues (pedido do Alan, 10/11/2026).
    antigo = conn.execute("SELECT nome_pt FROM disease_translations WHERE display_name_en = ?", (display_name_en,)).fetchone()
    if antigo and antigo["nome_pt"] and antigo["nome_pt"] != nome_pt:
        conn.execute("UPDATE OR IGNORE recommendation_notes SET doenca = ? WHERE doenca = ?", (nome_pt, antigo["nome_pt"]))
        conn.execute("DELETE FROM recommendation_notes WHERE doenca = ?", (antigo["nome_pt"],))
    editado = 1 if antigo and antigo["nome_pt"] and antigo["nome_pt"] != nome_pt else 0
    conn.execute(
        """
        INSERT INTO disease_translations (display_name_en, nome_pt, nome_cientifico, nome_editado) VALUES (?, ?, ?, ?)
        ON CONFLICT(display_name_en) DO UPDATE SET nome_pt = excluded.nome_pt, nome_cientifico = excluded.nome_cientifico,
            nome_editado = MAX(disease_translations.nome_editado, excluded.nome_editado)
        """,
        (display_name_en, nome_pt, nome_cientifico, editado),
    )
    conn.commit()
    conn.close()


def save_disease_germ_limits(display_name_en, temp_min, temp_max, ur_min, molhamento_horas, agua_livre_inibe):
    """Limites numericos de germinacao -- UNICA fonte tanto da luz de risco
    (verde/amarelo/vermelho, ver `_calc_risco_germinacao` em app.py) quanto
    do texto exibido na aba Manejo (gerado a partir destes numeros, ver
    `_formatar_condicoes_germinacao`). A linha ja precisa existir (toda
    doenca conhecida tem uma, via `ensure_disease_translations`)."""
    conn = get_db()
    conn.execute(
        """
        UPDATE disease_translations
        SET germ_temp_min = ?, germ_temp_max = ?, germ_ur_min = ?, germ_molhamento_horas = ?, germ_agua_livre_inibe = ?
        WHERE display_name_en = ?
        """,
        (temp_min, temp_max, ur_min, molhamento_horas, 1 if agua_livre_inibe else 0, display_name_en),
    )
    conn.commit()
    conn.close()


def get_all_fungicida_overrides():
    """chave: (doenca, tipo, idx) -> {ingrediente, classe, removido}"""
    conn = get_db()
    rows = conn.execute(
        "SELECT doenca, tipo, idx, ingrediente, classe, removido FROM fungicida_overrides"
    ).fetchall()
    conn.close()
    return {
        (r["doenca"], r["tipo"], r["idx"]): {
            "ingrediente": r["ingrediente"], "classe": r["classe"], "removido": bool(r["removido"]),
        }
        for r in rows
    }


def save_fungicida_override(doenca, tipo, idx, ingrediente, classe, removido):
    conn = get_db()
    conn.execute(
        """
        INSERT INTO fungicida_overrides (doenca, tipo, idx, ingrediente, classe, removido)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(doenca, tipo, idx) DO UPDATE SET
            ingrediente = excluded.ingrediente, classe = excluded.classe, removido = excluded.removido
        """,
        (doenca, tipo, idx, ingrediente, classe, 1 if removido else 0),
    )
    conn.commit()
    conn.close()


def delete_fungicida_override(doenca, tipo, idx):
    conn = get_db()
    conn.execute(
        "DELETE FROM fungicida_overrides WHERE doenca = ? AND tipo = ? AND idx = ?", (doenca, tipo, idx)
    )
    conn.commit()
    conn.close()


def get_fungicida_ordem(doenca, tipo, n):
    """Lista de `idx_original` (tamanho `n`) na ordem de exibicao atual --
    ordem natural (0..n-1) se essa doenca/tipo nunca foi reordenada pelo
    admin. Indices salvos que nao existem mais (fungicida_data.py mudou de
    tamanho) sao ignorados, e indices novos entram no final."""
    conn = get_db()
    rows = conn.execute(
        "SELECT idx_original FROM fungicida_ordem WHERE doenca = ? AND tipo = ? ORDER BY posicao",
        (doenca, tipo),
    ).fetchall()
    conn.close()
    order = [r["idx_original"] for r in rows if r["idx_original"] < n]
    faltando = [i for i in range(n) if i not in order]
    return order + faltando


def get_all_fungicida_ordem():
    """{(doenca, tipo): [idx_original ordenado por posicao]} -- todas as
    reordenacoes manuais (botao mover pra cima/baixo, aba Fungicidas) de
    uma vez so', pra quem monta recomendacao de VARIAS fazendas na mesma
    requisicao (aba Recomendacoes) nao abrir uma conexao nova por
    doenca/tipo/fazenda (bug de performance real, ver
    `app._ordem_fungicida_cached`). Sem o "faltando" (indices novos que
    ainda nao foram reordenados) -- isso depende de `n`, calculado por
    quem usa (mesma logica de `get_fungicida_ordem`)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT doenca, tipo, idx_original FROM fungicida_ordem ORDER BY doenca, tipo, posicao"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault((r["doenca"], r["tipo"]), []).append(r["idx_original"])
    return result


def set_fungicida_ordem(doenca, tipo, order):
    conn = get_db()
    conn.execute("DELETE FROM fungicida_ordem WHERE doenca = ? AND tipo = ?", (doenca, tipo))
    for posicao, idx_original in enumerate(order):
        conn.execute(
            "INSERT INTO fungicida_ordem (doenca, tipo, posicao, idx_original) VALUES (?, ?, ?, ?)",
            (doenca, tipo, posicao, idx_original),
        )
    conn.commit()
    conn.close()


def move_fungicida_item(doenca, tipo, idx_original, direction, n):
    """Troca a posicao do item com seu vizinho (`direction` = "up"/"down").
    Sem efeito se ja estiver na ponta correspondente."""
    order = get_fungicida_ordem(doenca, tipo, n)
    if idx_original not in order:
        return
    pos = order.index(idx_original)
    vizinho = pos - 1 if direction == "up" else pos + 1
    if 0 <= vizinho < len(order):
        order[pos], order[vizinho] = order[vizinho], order[pos]
        set_fungicida_ordem(doenca, tipo, order)


def get_all_fungicida_registro_bloqueado():
    """chave: (doenca, tipo, idx) -> set(culturas) SEM registro pra esse
    item -- ausencia (conjunto vazio) significa que tem registro (ou
    ainda nao foi conferido), continua aparecendo normalmente nas
    Recomendacoes/PDF/WhatsApp. So vira bloqueio quando o admin desmarca
    explicitamente a cultura na aba Fungicidas."""
    conn = get_db()
    rows = conn.execute("SELECT doenca, tipo, idx, cultura FROM fungicida_registro_bloqueado").fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault((r["doenca"], r["tipo"], r["idx"]), set()).add(r["cultura"])
    return result


def set_fungicida_registro_bloqueado(doenca, tipo, idx, culturas_bloqueadas):
    """Substitui o conjunto de culturas SEM registro pra esse item.
    `culturas_bloqueadas` vazio = tem registro pra todas as culturas
    ativas (estado padrao, sem nenhuma linha salva)."""
    conn = get_db()
    conn.execute(
        "DELETE FROM fungicida_registro_bloqueado WHERE doenca = ? AND tipo = ? AND idx = ?",
        (doenca, tipo, idx),
    )
    for cultura in culturas_bloqueadas:
        conn.execute(
            "INSERT INTO fungicida_registro_bloqueado (doenca, tipo, idx, cultura) VALUES (?, ?, ?, ?)",
            (doenca, tipo, idx, cultura),
        )
    conn.commit()
    conn.close()


def get_all_fungicida_notas():
    """doenca_en -> anotacao padrao da doenca (Biblioteca de fungicidas),
    usada nas Recomendacoes/texto/PDF quando a fazenda nao tem anotacao
    propria pra essa doenca."""
    conn = get_db()
    rows = conn.execute("SELECT doenca, nota FROM fungicida_nota_doenca").fetchall()
    conn.close()
    return {r["doenca"]: r["nota"] for r in rows}


def get_all_fungicida_monitoramento():
    """doenca_en -> {"texto": sintomas iniciais, "objetivo": objetivo da verificacao, "fonte"} (guia de manejo,
    aba Manejo e Fungicidas, pedido do Alan, 15/11/2026)."""
    conn = get_db()
    rows = conn.execute("SELECT doenca, texto, objetivo, fonte FROM fungicida_monitoramento").fetchall()
    conn.close()
    return {r["doenca"]: {"texto": r["texto"] or "", "objetivo": r["objetivo"] or "", "fonte": r["fonte"] or ""}
            for r in rows}


def set_fungicida_monitoramento(doenca, texto, objetivo=None, fonte=None):
    """`objetivo`/`fonte` None = nao mexe no que esta' gravado."""
    conn = get_db()
    row = conn.execute("SELECT objetivo, fonte FROM fungicida_monitoramento WHERE doenca = ?", (doenca,)).fetchone()
    if objetivo is None:
        objetivo = (row["objetivo"] or "") if row else ""
    if fonte is None:
        fonte = (row["fonte"] or "") if row else ""
    # Linha vazia fica gravada: no guia de manejo ela quer dizer "apagado de proposito" (sem ela, a
    # doenca do guia voltaria com o texto padrao).
    conn.execute(
        "INSERT INTO fungicida_monitoramento (doenca, texto, objetivo, fonte) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(doenca) DO UPDATE SET texto = excluded.texto, objetivo = excluded.objetivo, fonte = excluded.fonte",
        (doenca, texto or "", objetivo, fonte),
    )
    conn.commit()
    conn.close()


def mover_fungicida_monitoramento(origem, destino):
    """Passa o texto do guia de manejo de `origem` pra `destino` (destino ja' gravado fica)."""
    conn = get_db()
    conn.execute("UPDATE OR IGNORE fungicida_monitoramento SET doenca = ? WHERE doenca = ?", (destino, origem))
    conn.execute("DELETE FROM fungicida_monitoramento WHERE doenca = ?", (origem,))
    conn.commit()
    conn.close()


def set_fungicida_nota(doenca, nota):
    conn = get_db()
    if nota:
        conn.execute(
            "INSERT INTO fungicida_nota_doenca (doenca, nota) VALUES (?, ?) "
            "ON CONFLICT(doenca) DO UPDATE SET nota = excluded.nota",
            (doenca, nota),
        )
    else:
        conn.execute("DELETE FROM fungicida_nota_doenca WHERE doenca = ?", (doenca,))
    conn.commit()
    conn.close()


def get_all_fungicidas_importados():
    """doenca_en -> {"quimico": [...], "biologico": [...]} trazidos do
    Agrofit pra doenca que nao tem nada no fungicida_data.py (ver
    `fungicida_data.get_recomendacao`)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT doenca, tipo, ingrediente FROM fungicida_importado_item ORDER BY doenca, tipo, idx"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["doenca"], {}).setdefault(r["tipo"], []).append(r["ingrediente"])
    return result


def set_fungicidas_importados(doenca, tipo, ingredientes):
    conn = get_db()
    conn.execute("DELETE FROM fungicida_importado_item WHERE doenca = ? AND tipo = ?", (doenca, tipo))
    conn.executemany(
        "INSERT INTO fungicida_importado_item (doenca, tipo, idx, ingrediente) VALUES (?, ?, ?, ?)",
        [(doenca, tipo, i, ing) for i, ing in enumerate(ingredientes)],
    )
    conn.commit()
    conn.close()


def bloquear_cultura_nova_em_todos_quimicos(cultura):
    """Quando uma cultura nova e' cadastrada (matriz Doencas x Culturas, aba Doencas), bloqueia
    ela de saida em TODO quimico ja existente na biblioteca de
    fungicidas -- ninguem pesquisou registro pra essa cultura ainda,
    entao o padrao seguro e' exigir confirmacao explicita (o admin
    marca uma a uma as que de fato tem registro) em vez de assumir
    que ja esta tudo certo. So afeta quimicos que ja existiam antes
    dessa cultura ser criada -- chamado uma vez, no momento do cadastro."""
    import fungicida_data
    conn = get_db()
    for doenca_en in set(fungicida_data.RECOMENDACOES) | set(get_all_fungicidas_importados()):
        rec = fungicida_data.get_recomendacao(doenca_en)
        for idx in range(len(rec["quimicos"]["itens"])):
            conn.execute(
                "INSERT OR IGNORE INTO fungicida_registro_bloqueado (doenca, tipo, idx, cultura) VALUES (?, 'quimico', ?, ?)",
                (doenca_en, idx, cultura),
            )
    conn.commit()
    conn.close()


MOMENTOS = ("ts", "sulco", "folha")
TIPOS_PRODUTO = ("quimico", "biologico")

# As safras que cada fazenda acompanha em paralelo (ex.: soja na safra,
# milho safrinha na 2a safra, uma 3a cultura na 3a safra) -- (chave
# interna, rotulo exibido).
SAFRAS = [("safra1", "Safra"), ("safra2", "2ª Safra"), ("safra3", "3ª Safra")]

# Momento antigo, RETIRADO -- a grade "Produtos Fazenda" da aba
# Recomendacoes usava esse momento proprio (fora de MOMENTOS acima), em
# vez de mostrar/editar a mesma secao Folha da aba Fazendas. Unificado:
# a caixa de Recomendacoes agora le/escreve direto em momento="folha".
# So' fica aqui pra' `_migrar_estoque_rapido_para_folha` (ver init_db)
# achar e mover qualquer linha antiga ja salva com esse momento.
MOMENTO_ESTOQUE_RAPIDO = "geral"


def _catalogar_produto(conn, tipo, nome, ingrediente_ativo):
    """Alimenta `catalogo_produtos` (autocompletar de Produtos/
    Aplicacoes, ver templates/fazendas.html) -- chamado de dentro de
    `set_farm_produtos`/`set_farm_aplicacoes` (e do backfill em
    `init_db`) sempre que uma linha nao-vazia e' salva. Recebe a conexao
    JA ABERTA da funcao chamadora (nao abre/fecha/commita sozinha).
    Ignora silenciosamente se `nome` vier vazio -- nao ha nada pra
    catalogar."""
    if "\n" in (nome or ""):
        for parte in (nome or "").splitlines():
            _catalogar_produto(conn, tipo, parte, ingrediente_ativo)
        return
    nome = (nome or "").strip()
    if not nome:
        return
    ingrediente_ativo = (ingrediente_ativo or "").strip()
    conn.execute(
        """
        INSERT INTO catalogo_produtos (tipo, nome, ingrediente_ativo, atualizado_em)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (tipo, nome, ingrediente_ativo) DO UPDATE SET atualizado_em = excluded.atualizado_em
        """,
        (tipo, nome, ingrediente_ativo, _agora_cuiaba()),
    )


def _catalogar_variedade(conn, nome):
    """Mesma ideia de `_catalogar_produto`, pro campo Variedade (aba
    Plantio) -- sem par (nao tem um "ingrediente ativo" equivalente)."""
    nome = (nome or "").strip()
    if not nome:
        return
    conn.execute(
        """
        INSERT INTO catalogo_variedades (nome, atualizado_em) VALUES (?, ?)
        ON CONFLICT (nome) DO UPDATE SET atualizado_em = excluded.atualizado_em
        """,
        (nome, _agora_cuiaba()),
    )


def get_all_catalogo_produtos():
    """{"quimico": [{"nome","ingrediente_ativo"}, ...], "biologico": [...]}
    -- catalogo pra autocompletar (Produtos/Aplicacoes, ver
    templates/fazendas.html), cresce sozinho a cada save
    (`_catalogar_produto`). Entradas COM ingrediente ativo preenchido
    vem primeiro (garante que o autopreenchimento bidirecional ache o
    par informativo antes de um nome cadastrado so' via Aplicacoes, que
    nao tem campo de ingrediente ativo pra preencher), depois por nome."""
    conn = get_db()
    rows = conn.execute(
        "SELECT tipo, nome, ingrediente_ativo FROM catalogo_produtos "
        "ORDER BY (ingrediente_ativo != '') DESC, nome"
    ).fetchall()
    conn.close()
    resultado = {"quimico": [], "biologico": []}
    for r in rows:
        resultado.setdefault(r["tipo"], []).append({"nome": r["nome"], "ingrediente_ativo": r["ingrediente_ativo"]})
    return resultado


def get_all_catalogo_variedades():
    """Lista de variedades ja cadastradas (pra autocompletar o campo
    Variedade da aba Plantio), ordenada alfabeticamente."""
    conn = get_db()
    rows = conn.execute("SELECT nome FROM catalogo_variedades ORDER BY nome").fetchall()
    conn.close()
    return [r["nome"] for r in rows]


def em_uma_linha(texto):
    """Fungicidas digitados em varias linhas na caixa de Manejos (pedido do Alan, 05/12/2026) viram "A, B" fora dela."""
    return ", ".join(p.strip() for p in (texto or "").splitlines() if p.strip())


def get_all_farm_produtos(em_linha=True):
    """chave: site_name -> {(safra, momento, tipo): [{"data_anotacao", "nome", "ingrediente_ativo"}, ...]}
    (na ordem em que foram salvos -- usado pela aba Fazendas e Recomendacoes). `em_linha=False` (so' Manejos) mantem
    as quebras de linha do nome."""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, site_name, safra, momento, tipo, data_anotacao, nome, ingrediente_ativo, talhao, caixa "
        "FROM farm_produtos ORDER BY id"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        bucket = result.setdefault(r["site_name"], {})
        bucket.setdefault((r["safra"], r["momento"], r["tipo"]), []).append({
            "data_anotacao": r["data_anotacao"] or "",
            "nome": em_uma_linha(r["nome"]) if em_linha else (r["nome"] or ""),
            "ingrediente_ativo": r["ingrediente_ativo"] or "",
            "talhao": r["talhao"] or "",
            "caixa": r["caixa"], "id": r["id"],
        })
    return result


def set_farm_produtos(site_name, safra, momento, tipo, linhas):
    """Substitui as linhas preenchidas daquela grade (safra x momento x
    tipo) da fazenda -- linhas totalmente vazias (data/anotacao, nome e
    ingrediente_ativo em branco) sao descartadas, nao ocupam uma "box" a
    toa. `linhas` e' uma lista de tuplas (data_anotacao, nome, ingrediente_ativo)."""
    conn = get_db()
    conn.execute(
        "DELETE FROM farm_produtos WHERE site_name = ? AND safra = ? AND momento = ? AND tipo = ?",
        (site_name, safra, momento, tipo),
    )
    for data_anotacao, nome, ingrediente_ativo in linhas:
        data_anotacao = (data_anotacao or "").strip()
        nome = (nome or "").strip()
        ingrediente_ativo = (ingrediente_ativo or "").strip()
        if data_anotacao or nome or ingrediente_ativo:
            conn.execute(
                """
                INSERT INTO farm_produtos (site_name, safra, momento, tipo, data_anotacao, nome, ingrediente_ativo)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (site_name, safra, momento, tipo, data_anotacao, nome, ingrediente_ativo),
            )
            _catalogar_produto(conn, tipo, nome, ingrediente_ativo)
    conn.commit()
    conn.close()



def produtos_por_data(produtos):
    """Produtos de folha agrupados pela data de aplicacao (pedido do Alan, 16/11/2026): [{"data", "quimico": [...],
    "biologico": [...]}], na ordem das aplicacoes -- "25DAP" pelo numero, data pelo dia, texto livre depois e sem data
    por ultimo. Cada item = {"nome", "ingrediente_ativo"}."""
    grupos = {}
    for tipo in TIPOS_PRODUTO:
        for p in (produtos or {}).get(tipo) or []:
            nome = (p.get("nome") or "").strip()
            if not nome:
                continue
            data = (p.get("data_anotacao") or "").strip()
            g = grupos.setdefault(re.sub(r"\s+", "", data.lower()), {"data": data, "quimico": [], "biologico": []})
            g[tipo].append({"nome": nome, "ingrediente_ativo": (p.get("ingrediente_ativo") or "").strip()})

    def chave(g):
        d = g["data"]
        if not d:
            return (3, 0, "")
        dap = re.match(r"^\s*(\d+)\s*(dap|dae|dias?)\b", d, re.I)
        if dap:
            return (0, int(dap.group(1)), d)
        for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y"):
            try:
                return (1, datetime.strptime(d, fmt).toordinal(), d)
            except ValueError:
                pass
        return (2, 0, d.lower())
    return sorted(grupos.values(), key=chave)

def set_farm_produtos_caixas(site_name, safra, momento, caixas):
    """TS/Sulco/Folha em boxes (pedido do Alan, 12/11/2026): cada box =
    (data, talhao, fungicidas quimicos, fungicidas biologicos), igual a
    Aplicacoes. Cada box vira ate' 2 linhas (quimico e biologico) com o
    mesmo `caixa`; o ingrediente ativo de um produto que ja' existia fica."""
    conn = get_db()
    ia_antigo = {(r["tipo"], (r["nome"] or "").strip().lower()): r["ingrediente_ativo"] for r in conn.execute(
        "SELECT tipo, nome, ingrediente_ativo FROM farm_produtos WHERE site_name = ? AND safra = ? AND momento = ?",
        (site_name, safra, momento))}
    conn.execute("DELETE FROM farm_produtos WHERE site_name = ? AND safra = ? AND momento = ?", (site_name, safra, momento))
    n = 0
    for data, talhao, quimicos, biologicos in caixas:
        data, talhao = (data or "").strip(), (talhao or "").strip()
        quimicos, biologicos = (quimicos or "").strip(), (biologicos or "").strip()
        if not (data or talhao or quimicos or biologicos):
            continue
        linhas = [(t, nome) for t, nome in (("quimico", quimicos), ("biologico", biologicos)) if nome] or [("quimico", "")]
        for tipo, nome in linhas:
            ia = ia_antigo.get((tipo, nome.lower())) or ""
            conn.execute(
                "INSERT INTO farm_produtos (site_name, safra, momento, tipo, data_anotacao, nome, ingrediente_ativo, talhao, caixa) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (site_name, safra, momento, tipo, data, nome, ia, talhao, n),
            )
            if nome:
                _catalogar_produto(conn, tipo, nome, ia)
        n += 1
    conn.commit()
    conn.close()


def get_all_farm_plantio():
    """chave: site_name -> {safra: [{"data_plantio", "talhao", "variedade", "ciclo_dias"}, ...]}"""
    conn = get_db()
    rows = conn.execute(
        "SELECT site_name, safra, data_plantio, talhao, variedade, ciclo_dias FROM farm_plantio ORDER BY id"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        bucket = result.setdefault(r["site_name"], {})
        bucket.setdefault(r["safra"], []).append({
            "data_plantio": r["data_plantio"] or "",
            "talhao": r["talhao"] or "",
            "variedade": r["variedade"] or "",
            "ciclo_dias": r["ciclo_dias"] or "",
        })
    return result


def set_farm_plantio(site_name, safra, linhas):
    """`linhas` e' uma lista de tuplas (data_plantio, talhao, variedade, ciclo_dias);
    linhas totalmente vazias sao descartadas."""
    conn = get_db()
    conn.execute("DELETE FROM farm_plantio WHERE site_name = ? AND safra = ?", (site_name, safra))
    for data_plantio, talhao, variedade, ciclo_dias in linhas:
        data_plantio = (data_plantio or "").strip()
        talhao = (talhao or "").strip()
        variedade = (variedade or "").strip()
        ciclo_dias = (ciclo_dias or "").strip()
        if data_plantio or talhao or variedade or ciclo_dias:
            conn.execute(
                "INSERT INTO farm_plantio (site_name, safra, data_plantio, talhao, variedade, ciclo_dias) VALUES (?, ?, ?, ?, ?, ?)",
                (site_name, safra, data_plantio, talhao, variedade, ciclo_dias),
            )
            _catalogar_variedade(conn, variedade)
    conn.commit()
    conn.close()


def get_all_farm_aplicacoes(em_linha=True):
    """chave: site_name -> {safra: [{"data_aplicacao", "talhao",
    "fungicidas_quimicos", "fungicidas_biologicos"}, ...]} (`em_linha=False`, so' Manejos: fungicidas com as quebras
    de linha)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT site_name, safra, data_aplicacao, talhao, fungicidas_quimicos, fungicidas_biologicos "
        "FROM farm_aplicacoes ORDER BY id"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        bucket = result.setdefault(r["site_name"], {})
        bucket.setdefault(r["safra"], []).append({
            "data_aplicacao": r["data_aplicacao"] or "",
            "talhao": r["talhao"] or "",
            "fungicidas_quimicos": em_uma_linha(r["fungicidas_quimicos"]) if em_linha else (r["fungicidas_quimicos"] or ""),
            "fungicidas_biologicos": em_uma_linha(r["fungicidas_biologicos"]) if em_linha else (r["fungicidas_biologicos"] or ""),
        })
    return result


def set_farm_aplicacoes(site_name, safra, linhas):
    """`linhas` e' uma lista de tuplas (data_aplicacao, talhao,
    fungicidas_quimicos, fungicidas_biologicos); linhas totalmente vazias
    sao descartadas."""
    conn = get_db()
    conn.execute("DELETE FROM farm_aplicacoes WHERE site_name = ? AND safra = ?", (site_name, safra))
    for data_aplicacao, talhao, fungicidas_quimicos, fungicidas_biologicos in linhas:
        data_aplicacao = (data_aplicacao or "").strip()
        talhao = (talhao or "").strip()
        fungicidas_quimicos = (fungicidas_quimicos or "").strip()
        fungicidas_biologicos = (fungicidas_biologicos or "").strip()
        if data_aplicacao or talhao or fungicidas_quimicos or fungicidas_biologicos:
            conn.execute(
                "INSERT INTO farm_aplicacoes (site_name, safra, data_aplicacao, talhao, "
                "fungicidas_quimicos, fungicidas_biologicos) VALUES (?, ?, ?, ?, ?, ?)",
                (site_name, safra, data_aplicacao, talhao, fungicidas_quimicos, fungicidas_biologicos),
            )
            _catalogar_produto(conn, "quimico", fungicidas_quimicos, "")
            _catalogar_produto(conn, "biologico", fungicidas_biologicos, "")
    conn.commit()
    conn.close()


def get_all_farm_espacamento_plantio():
    """chave: (site_name, safra) -> espacamento (texto livre, ex.: "45
    cm") -- so tem linha pra fazenda+safra que ja teve o espacamento
    preenchido."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, safra, espacamento FROM farm_espacamento_plantio").fetchall()
    conn.close()
    return {(r["site_name"], r["safra"]): r["espacamento"] for r in rows}


def set_farm_espacamento_plantio(site_name, safra, espacamento):
    """espacamento = "" (ou None) remove a linha daquela safra."""
    conn = get_db()
    espacamento = (espacamento or "").strip()
    if espacamento:
        conn.execute(
            """
            INSERT INTO farm_espacamento_plantio (site_name, safra, espacamento) VALUES (?, ?, ?)
            ON CONFLICT(site_name, safra) DO UPDATE SET espacamento = excluded.espacamento
            """,
            (site_name, safra, espacamento),
        )
    else:
        conn.execute("DELETE FROM farm_espacamento_plantio WHERE site_name = ? AND safra = ?", (site_name, safra))
    conn.commit()
    conn.close()


def get_all_farm_culturas():
    """chave: (site_name, safra) -> {"cultura", "updated_at"} -- so tem
    linha para fazenda+safra que ja tiveram a cultura definida."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, safra, cultura, updated_at FROM farm_culturas").fetchall()
    conn.close()
    return {(r["site_name"], r["safra"]): {"cultura": r["cultura"], "updated_at": r["updated_at"]} for r in rows}


def set_farm_cultura(site_name, safra, cultura):
    """cultura = "" (ou None) remove o filtro daquela safra -- volta a
    mostrar todas as doencas, como se nunca tivesse sido definida."""
    conn = get_db()
    if cultura:
        conn.execute(
            """
            INSERT INTO farm_culturas (site_name, safra, cultura, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(site_name, safra) DO UPDATE SET cultura = excluded.cultura, updated_at = excluded.updated_at
            """,
            (site_name, safra, cultura, _agora_cuiaba()),
        )
    else:
        conn.execute("DELETE FROM farm_culturas WHERE site_name = ? AND safra = ?", (site_name, safra))
    conn.commit()
    conn.close()


@_cache_requisicao
def get_all_weather_station_overrides():
    """site_name -> {"codigo": ..., "country_code": ...} da estacao
    escolhida na aba Fazendas pra alimentar a previsao (Open-Meteo passa a
    usar a coordenada dessa estacao em vez da coordenada da propria
    fazenda) -- `country_code` diz qual catalogo o codigo pertence
    ('BR'=INMET, 'CL'=DMC, ver countries.py). So os sites com escolha
    manual aparecem aqui -- sem entrada, o padrao e' usar a coordenada da
    fazenda."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, estacao_codigo, country_code FROM weather_station_overrides").fetchall()
    conn.close()
    return {r["site_name"]: {"codigo": r["estacao_codigo"], "country_code": r["country_code"]} for r in rows}


def set_weather_station_override(site_name, estacao_codigo, country_code="BR"):
    """estacao_codigo = "" (ou None) e' a escolha explicita "coordenada da
    propria fazenda" -- GRAVA a linha mesmo assim (com codigo vazio) em vez
    de apagar. Se apagasse a linha, `app._auto_detectar_estacoes_novas`
    (que so age em site "ainda sem nenhuma linha") ia enxergar esse site
    como "nunca decidido" no proximo request e escolher uma estacao
    sozinha de novo, desfazendo a escolha do cliente sem ele mexer em
    nada -- bug real ja visto em producao. Todo lugar que le esse dict
    (`get_all_weather_station_overrides`) ja trata codigo vazio como "sem
    estacao escolhida, usa coordenada propria" (`if escolha["codigo"]:
    ...`), entao manter a linha nao muda nenhum comportamento visivel."""
    conn = get_db()
    conn.execute(
        """
        INSERT INTO weather_station_overrides (site_name, estacao_codigo, country_code) VALUES (?, ?, ?)
        ON CONFLICT(site_name) DO UPDATE SET estacao_codigo = excluded.estacao_codigo, country_code = excluded.country_code
        """,
        (site_name, estacao_codigo or "", country_code),
    )
    conn.commit()
    conn.close()


@_cache_requisicao
def get_all_site_countries():
    """site_name -> codigo do pais (ISO 3166-1 alpha-2, ex. 'BR'/'CL')
    escolhido na aba Fazendas -- decide qual fronteira/estacoes aparecem
    pra essa fazenda no Mapa/Mapa Interpolado. So os sites com escolha
    manual aparecem aqui -- sem entrada, o padrao e' 'BR' (ver
    `countries.DEFAULT_COUNTRY`), preservando o comportamento de sempre
    pras fazendas ja cadastradas antes dessa coluna existir."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, country_code FROM site_country_overrides").fetchall()
    conn.close()
    return {r["site_name"]: r["country_code"] for r in rows}


def get_site_country(site_name):
    return get_all_site_countries().get(site_name, "BR")


def set_site_country(site_name, country_code):
    """country_code = "" (ou None) remove a escolha manual -- volta pro
    padrao 'BR'."""
    conn = get_db()
    if country_code:
        conn.execute(
            """
            INSERT INTO site_country_overrides (site_name, country_code) VALUES (?, ?)
            ON CONFLICT(site_name) DO UPDATE SET country_code = excluded.country_code
            """,
            (site_name, country_code),
        )
    else:
        conn.execute("DELETE FROM site_country_overrides WHERE site_name = ?", (site_name,))
    conn.commit()
    conn.close()


@_cache_requisicao
def get_all_site_solos():
    """site_name -> {"classe":, "ordem":, "fonte":} (tipo de solo
    RESOLVIDO SOZINHO pela coordenada da fazenda -- Embrapa/PronaSolos
    ou, fora do Brasil, SoilGrids; ver `app._auto_detectar_solos_novos`
    e `soil_service`/`soilgrids_service`). Diferente do pais/estacao,
    NAO e' escolhido a mao -- e' um fato fisico do local. `classe` None
    significa "ja tentou resolver, mas nao ha' dado disponivel" (fora do
    Brasil sem SoilGrids acessivel, ou caiu em area de agua) -- ainda
    assim aparece aqui (com `classe` None), pra nao tentar de novo a
    cada request."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, classe, ordem, fonte FROM site_solo_cache").fetchall()
    conn.close()
    return {r["site_name"]: {"classe": r["classe"], "ordem": r["ordem"], "fonte": r["fonte"]} for r in rows}


def set_site_solo(site_name, resultado):
    """`resultado` e' o dict devolvido por `soil_service.tipo_solo_embrapa`/
    `soilgrids_service.tipo_solo_soilgrids` (classe/ordem/fonte), ou None
    quando nenhuma das duas fontes achou dado pra essa coordenada --
    grava mesmo assim (com campos None), pra marcar como ja' tentado."""
    resultado = resultado or {}
    conn = get_db()
    conn.execute(
        """
        INSERT INTO site_solo_cache (site_name, classe, ordem, fonte, resolvido_em) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(site_name) DO UPDATE SET classe = excluded.classe, ordem = excluded.ordem,
            fonte = excluded.fonte, resolvido_em = excluded.resolvido_em
        """,
        (site_name, resultado.get("classe"), resultado.get("ordem"), resultado.get("fonte"), _agora_cuiaba()),
    )
    conn.commit()
    conn.close()


def get_all_site_display_names():
    """site_name -> nome de exibicao escolhido na aba Fazendas, pra
    fazenda REAL (vinda do BioScout) -- so' os sites com escolha manual
    aparecem aqui; sem entrada, quem le isso cai no nome derivado do
    proprio site_name (ver `app._nome_exibicao`). NAO se aplica a fazenda
    virtual/estimada -- essa ja tem nome proprio editavel desde sempre
    (`nome` em `virtual_farms`, ver `update_virtual_farm`); essa tabela e'
    so' o equivalente pra fazenda real, cujo site_name (chave de casamento
    com o CSV do BioScout) nunca pode mudar."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, nome_exibicao FROM site_display_names").fetchall()
    conn.close()
    return {r["site_name"]: r["nome_exibicao"] for r in rows}


def set_site_display_name(site_name, nome_exibicao):
    """nome_exibicao = "" (ou None) remove a escolha manual -- volta a
    usar o nome derivado do site_name (ver `app._nome_exibicao`)."""
    nome_exibicao = (nome_exibicao or "").strip()
    conn = get_db()
    if nome_exibicao:
        conn.execute(
            """
            INSERT INTO site_display_names (site_name, nome_exibicao) VALUES (?, ?)
            ON CONFLICT(site_name) DO UPDATE SET nome_exibicao = excluded.nome_exibicao
            """,
            (site_name, nome_exibicao),
        )
    else:
        conn.execute("DELETE FROM site_display_names WHERE site_name = ?", (site_name,))
    conn.commit()
    conn.close()


def get_farm_ndvi_cars(site_name):
    """Lista (sem o KML, que pode ser grande) dos CAR anexados a essa
    fazenda, do mais antigo pro mais novo -- usada pra listar os CARs ja
    cadastrados na aba NDVI."""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, nome, criado_em, usar FROM farm_ndvi_car WHERE site_name = ? ORDER BY criado_em, id",
        (site_name,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_farm_ndvi_cars():
    """site_name -> lista de CARs (sem KML) -- usada pra montar a tela
    NDVI de todas as fazendas de uma vez sem carregar todo KML."""
    conn = get_db()
    rows = conn.execute(
        "SELECT site_name, id, nome, criado_em, usar FROM farm_ndvi_car ORDER BY site_name, criado_em, id"
    ).fetchall()
    conn.close()
    por_site = {}
    for r in rows:
        por_site.setdefault(r["site_name"], []).append(
            {"id": r["id"], "nome": r["nome"], "criado_em": r["criado_em"], "usar": bool(r["usar"])}
        )
    return por_site


def get_farm_ndvi_cars_kml(site_name):
    """KML de TODOS os CAR anexados a essa fazenda, na ordem em que
    foram anexados -- usado na hora de gerar o NDVI (o poligono de todos
    eles e' combinado num so', ver `ndvi_service`/`pre_visualizar_ndvi`
    em app.py)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT kml, usar FROM farm_ndvi_car WHERE site_name = ? ORDER BY criado_em, id", (site_name,)
    ).fetchall()
    conn.close()
    # So' os marcados "Usar no NDVI"; nenhum marcado = todos (nao deixa a fazenda sem NDVI).
    marcados = [r["kml"] for r in rows if r["usar"]]
    return marcados or [r["kml"] for r in rows]


def add_farm_ndvi_car(site_name, nome, kml):
    """Anexa mais um CAR a fazenda -- NAO substitui os anteriores, cada
    CAR fica numa linha propria, removivel independente (ver
    `delete_farm_ndvi_car`). Devolve o id."""
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO farm_ndvi_car (site_name, nome, kml, criado_em) VALUES (?, ?, ?, ?)",
        (site_name, nome, kml, _agora_cuiaba()),
    )
    novo_id = cur.lastrowid
    # O CAR anexado muda o contorno combinado da fazenda -- a ultima
    # imagem cacheada (se tiver) nao vale mais.
    conn.execute(
        "UPDATE farm_ndvi_area SET imagem = NULL, imagem_gerada_em = NULL WHERE site_name = ?", (site_name,)
    )
    conn.commit()
    conn.close()
    return novo_id


def get_farm_ndvi_car(car_id, site_name):
    """Um CAR da fazenda com o KML (ver/baixar na aba NDVI, pedido do Alan, 17/11/2026)."""
    conn = get_db()
    r = conn.execute(
        "SELECT id, nome, kml, criado_em FROM farm_ndvi_car WHERE id = ? AND site_name = ?", (car_id, site_name)
    ).fetchone()
    conn.close()
    return dict(r) if r else None


def set_farm_ndvi_car_usar(car_id, site_name, usar):
    """Marca/desmarca o CAR pra entrar no NDVI; a imagem guardada da fazenda deixa de valer."""
    conn = get_db()
    cur = conn.execute("UPDATE farm_ndvi_car SET usar = ? WHERE id = ? AND site_name = ?",
                       (1 if usar else 0, car_id, site_name))
    conn.execute("UPDATE farm_ndvi_area SET imagem = NULL, imagem_gerada_em = NULL WHERE site_name = ?", (site_name,))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def renomear_farm_ndvi_car(car_id, site_name, nome):
    conn = get_db()
    cur = conn.execute("UPDATE farm_ndvi_car SET nome = ? WHERE id = ? AND site_name = ?", (nome, car_id, site_name))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def delete_farm_ndvi_car(car_id, site_name):
    """Remove um CAR especifico da fazenda (`site_name` filtrado pelo
    mesmo motivo de `get_farm_ndvi_historico_imagem` -- fecha o vinculo
    entre o id pedido e uma fazenda que o usuario tem acesso)."""
    conn = get_db()
    conn.execute("DELETE FROM farm_ndvi_car WHERE id = ? AND site_name = ?", (car_id, site_name))
    conn.execute(
        "UPDATE farm_ndvi_area SET imagem = NULL, imagem_gerada_em = NULL WHERE site_name = ?", (site_name,)
    )
    conn.commit()
    conn.close()


def save_farm_ndvi_image(site_name, imagem_bytes):
    conn = get_db()
    conn.execute(
        """
        INSERT INTO farm_ndvi_area (site_name, imagem, imagem_gerada_em) VALUES (?, ?, ?)
        ON CONFLICT(site_name) DO UPDATE SET imagem = excluded.imagem, imagem_gerada_em = excluded.imagem_gerada_em
        """,
        (site_name, imagem_bytes, _agora_cuiaba()),
    )
    conn.commit()
    conn.close()


def get_farm_ndvi_image(site_name):
    """Bytes do PNG gerado mais recente, ou None se nunca gerado."""
    conn = get_db()
    row = conn.execute("SELECT imagem FROM farm_ndvi_area WHERE site_name = ?", (site_name,)).fetchone()
    conn.close()
    return row["imagem"] if row and row["imagem"] else None


NDVI_HISTORICO_MAX_POR_FAZENDA = 8


def add_farm_ndvi_historico(site_name, data_alvo, imagem_bytes, cobertura_nuvens=None, thumbnail_bytes=None):
    """Guarda mais uma imagem no historico (nao sobrescreve as anteriores)
    -- cada "Gerar NDVI" vira uma entrada nova na galeria da aba NDVI,
    permitindo comparar datas diferentes em vez de so' ver a mais recente.
    `data_alvo` e' a data REAL da cena Sentinel-2 escolhida (a mais proxima
    da data pedida com cobertura de nuvens aceitavel), nao necessariamente
    a data que o usuario digitou. Guarda no maximo
    `NDVI_HISTORICO_MAX_POR_FAZENDA` imagens por fazenda -- a mais antiga e'
    apagada automaticamente quando esse limite e' ultrapassado, senao o
    banco (um arquivo unico) cresce sem parar conforme a galeria e' usada."""
    conn = get_db()
    conn.execute(
        "INSERT INTO farm_ndvi_historico (site_name, data_alvo, imagem, gerado_em, cobertura_nuvens, thumbnail) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (site_name, data_alvo, imagem_bytes, _agora_cuiaba(), cobertura_nuvens, thumbnail_bytes),
    )
    excedentes = conn.execute(
        "SELECT id FROM farm_ndvi_historico WHERE site_name = ? ORDER BY data_alvo DESC, id DESC "
        "LIMIT -1 OFFSET ?",
        (site_name, NDVI_HISTORICO_MAX_POR_FAZENDA),
    ).fetchall()
    if excedentes:
        conn.executemany(
            "DELETE FROM farm_ndvi_historico WHERE id = ?", [(r["id"],) for r in excedentes]
        )
    conn.commit()
    conn.close()


def ndvi_historico_tem_data(site_name, data_alvo):
    """True se ja existe uma entrada no historico dessa fazenda pra essa
    `data_alvo` exata -- `farm_ndvi_historico` nao tem constraint unica
    nesse par, entao quem gera automaticamente (ver
    `app._run_scheduled_ndvi_sends`) precisa checar isso na mao antes de
    inserir, senao duplica a MESMA cena todo ciclo em que nenhuma cena
    nova aparecer (comum, dado o revisit de ~5 dias do Sentinel-2)."""
    conn = get_db()
    row = conn.execute(
        "SELECT 1 FROM farm_ndvi_historico WHERE site_name = ? AND data_alvo = ? LIMIT 1",
        (site_name, data_alvo),
    ).fetchone()
    conn.close()
    return row is not None


_NDVI_FREQUENCIA_DIAS = {"semanal": 7, "quinzenal": 14, "mensal": 30}


def get_all_ndvi_agendamentos():
    """{site_name: {"frequencia":, "proxima_execucao": date, "hora": int}}
    -- so' fazendas com agendamento automatico ativo aparecem aqui (ver
    `set_ndvi_agendamento`). `hora` e' individual por fazenda (pedido
    explicito do usuario, pra poder espalhar os envios ao longo do dia
    em vez de todos saindo no mesmo horario -- ver
    `app._run_scheduled_ndvi_sends`)."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, frequencia, proxima_execucao, hora FROM ndvi_agendamento").fetchall()
    conn.close()
    return {
        r["site_name"]: {
            "frequencia": r["frequencia"],
            "proxima_execucao": datetime.strptime(r["proxima_execucao"], "%Y-%m-%d").date(),
            "hora": r["hora"],
        }
        for r in rows
    }


def set_ndvi_agendamento(site_name, data_inicio, frequencia, hora=None):
    """Ativa (ou substitui) o agendamento automatico de NDVI dessa
    fazenda -- `data_inicio` (date) vira a primeira `proxima_execucao`.
    `frequencia` vazio/None APAGA a linha (desativa o agendamento),
    mesma semantica de `set_weather_station_override`. `hora` (0-23,
    individual por fazenda) usa `get_whatsapp_send_hour()` como default
    quando nao informado (mesmo valor que ja preenche o campo na tela)."""
    conn = get_db()
    if not frequencia:
        conn.execute("DELETE FROM ndvi_agendamento WHERE site_name = ?", (site_name,))
    else:
        if hora is None:
            hora = get_whatsapp_send_hour()
        conn.execute(
            """
            INSERT INTO ndvi_agendamento (site_name, frequencia, proxima_execucao, hora) VALUES (?, ?, ?, ?)
            ON CONFLICT(site_name) DO UPDATE SET frequencia = excluded.frequencia,
                proxima_execucao = excluded.proxima_execucao, hora = excluded.hora
            """,
            (site_name, frequencia, data_inicio.isoformat(), hora),
        )
    conn.commit()
    conn.close()


def avancar_ndvi_agendamento(site_name, a_partir_de):
    """Empurra `proxima_execucao` pra frente a partir de `a_partir_de`
    (a data REAL da tentativa, hoje -- nao a data agendada anterior),
    pelo intervalo da frequencia dessa fazenda. Ancorar em "hoje" (em vez
    de acumular a partir do ciclo perdido) evita uma rajada de tentativas
    em atraso se o servidor ficar fora do ar por varios dias -- so'
    retoma o ciclo normal a partir de quando rodar de novo. Nao faz nada
    se a fazenda nao tiver agendamento ativo (ja foi desativado no meio
    do processamento, por exemplo)."""
    conn = get_db()
    row = conn.execute("SELECT frequencia FROM ndvi_agendamento WHERE site_name = ?", (site_name,)).fetchone()
    if row:
        dias = _NDVI_FREQUENCIA_DIAS.get(row["frequencia"], 7)
        proxima = a_partir_de + timedelta(days=dias)
        conn.execute(
            "UPDATE ndvi_agendamento SET proxima_execucao = ? WHERE site_name = ?",
            (proxima.isoformat(), site_name),
        )
        conn.commit()
    conn.close()


def get_ndvi_ativos(site_name):
    """Telefones marcados como "ativos" pra NDVI dessa fazenda -- usado
    tanto pra pre-marcar a caixa no envio manual (aba NDVI) quanto pra
    decidir quem recebe o envio automatico agendado (ver
    `app._run_scheduled_ndvi_sends`). Vazio por padrao (nenhuma linha
    ainda) -- comeca desmarcado ate' o usuario marcar e salvar."""
    conn = get_db()
    rows = conn.execute("SELECT telefone FROM ndvi_whatsapp_ativos WHERE site_name = ?", (site_name,)).fetchall()
    conn.close()
    return {r["telefone"] for r in rows}


def set_ndvi_ativo(site_name, telefone, ativo):
    conn = get_db()
    if ativo:
        conn.execute(
            "INSERT OR IGNORE INTO ndvi_whatsapp_ativos (site_name, telefone) VALUES (?, ?)",
            (site_name, telefone),
        )
    else:
        conn.execute(
            "DELETE FROM ndvi_whatsapp_ativos WHERE site_name = ? AND telefone = ?", (site_name, telefone)
        )
    conn.commit()
    conn.close()


def get_farm_ndvi_historico(site_name):
    """Lista (sem os bytes da imagem, que pode ser grande) ordenada da mais
    recente pra mais antiga -- usada pra montar a galeria de miniaturas."""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, data_alvo, gerado_em, cobertura_nuvens FROM farm_ndvi_historico "
        "WHERE site_name = ? ORDER BY data_alvo DESC, id DESC",
        (site_name,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_farm_ndvi_historico_item(historico_id, site_name):
    """Metadado (sem os bytes da imagem) de UMA entrada do historico --
    usado na pagina de visualizacao com zoom, pra mostrar data/nuvens."""
    conn = get_db()
    row = conn.execute(
        "SELECT id, data_alvo, gerado_em, cobertura_nuvens FROM farm_ndvi_historico WHERE id = ? AND site_name = ?",
        (historico_id, site_name),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_farm_ndvi_historico_imagem(historico_id, site_name):
    """`site_name` tambem filtrado (alem do id) pra garantir que a imagem
    pedida realmente pertence a uma fazenda que o usuario tem acesso --
    a rota ja' checa a permissao pro `site_name`, isso so' fecha o vinculo
    entre o id pedido e esse site."""
    conn = get_db()
    row = conn.execute(
        "SELECT imagem FROM farm_ndvi_historico WHERE id = ? AND site_name = ?", (historico_id, site_name)
    ).fetchone()
    conn.close()
    return row["imagem"] if row else None


def get_farm_ndvi_historico_thumbnail(historico_id, site_name):
    """Miniatura pra galeria (ver `ndvi_service.gerar_thumbnail`), como
    (bytes, mimetype) -- cai pra imagem cheia (PNG) se for um item salvo
    antes dessa coluna existir."""
    conn = get_db()
    row = conn.execute(
        "SELECT thumbnail, imagem FROM farm_ndvi_historico WHERE id = ? AND site_name = ?",
        (historico_id, site_name),
    ).fetchone()
    conn.close()
    if not row:
        return None, None
    if row["thumbnail"]:
        return row["thumbnail"], "image/jpeg"
    return row["imagem"], "image/png"


def delete_farm_ndvi_historico_item(historico_id, site_name):
    """Remove uma imagem especifica da galeria (`site_name` filtrado pelo
    mesmo motivo de `get_farm_ndvi_historico_imagem`)."""
    conn = get_db()
    conn.execute("DELETE FROM farm_ndvi_historico WHERE id = ? AND site_name = ?", (historico_id, site_name))
    conn.commit()
    conn.close()


def get_culturas():
    """Lista de 12 nomes na ordem dos slots (com "" nos ainda nao
    preenchidos) -- editavel direto no cabecalho da matriz Doencas x
    Culturas (aba Doencas)."""
    conn = get_db()
    rows = conn.execute("SELECT slot, nome FROM culturas ORDER BY slot").fetchall()
    conn.close()
    return [r["nome"] or "" for r in rows]


def get_grupos_culturas():
    """Tipo de cada um dos 12 slots de cultura ("cereais"/"hf"/"cana" ou ""),
    escolhido na aba Doencas/Culturas (pedido do Alan, 08/11/2026) -- e' o
    que liga a cultura ao "Tipo de cultura" do cadastro. Por slot, pra
    renomear a cultura nao perder o tipo."""
    try:
        grupos = json.loads(get_setting("grupos_culturas") or "[]")
    except ValueError:
        grupos = []
    grupos = [g if isinstance(g, str) else "" for g in grupos][:12]
    return grupos + [""] * (12 - len(grupos))


def set_grupos_culturas(grupos):
    set_setting("grupos_culturas", json.dumps([g or "" for g in grupos][:12]))


def get_culturas_ativas():
    """So os nomes ja preenchidos -- usado nos seletores de cultura atual
    por fazenda (Fazendas/Recomendacoes) e na matriz de doencas."""
    return [c for c in get_culturas() if c]


def set_culturas(nomes):
    """Substitui os 12 nomes (na ordem dos slots) -- editado direto no
    cabecalho da matriz Doencas x Culturas (aba Doencas), no lugar da
    antiga aba separada "Nome Culturas". Quando um slot que JA tinha nome
    recebe um nome DIFERENTE (renomear -- corrigir digitacao, por
    exemplo -- e nao um slot vazio virando novo), migra as referencias
    por NOME nas tabelas dependentes (`doenca_cultura`, marcacao da
    matriz; `fungicida_registro_bloqueado`, registro por cultura na
    Biblioteca de Fungicidas; `farm_culturas`, "Cultura atual" escolhida
    por fazenda) do nome antigo pro novo -- essas tabelas guardam a
    cultura pelo NOME, nao pelo slot, entao sem essa migracao um simples
    renomeio perderia toda marcacao/registro ja feito pra aquela cultura.
    Se o novo nome ja' e' usado por OUTRO slot (colisao rara, tipo
    digitar errado o nome de uma cultura ja existente), a marcacao antiga
    e' descartada em vez de duplicar (`UPDATE OR IGNORE` + `DELETE` da
    sobra, mesmo padrao de `merge_duplicate_disease_translations`).
    Devolve a lista dos nomes GENUINAMENTE novos (slot que estava vazio
    antes) -- um renomeio nao conta como novo, ja que o registro por
    quimico dele ja existia e foi migrado junto; o chamador usa essa
    lista pra decidir quem precisa do bloqueio de seguranca em todo
    quimico (`bloquear_cultura_nova_em_todos_quimicos`)."""
    antigos = get_culturas()
    genuinamente_novos = []
    conn = get_db()
    for slot, nome in enumerate(nomes[:12]):
        nome = (nome or "").strip()
        antigo = antigos[slot] if slot < len(antigos) else ""
        if not antigo and nome:
            genuinamente_novos.append(nome)
        elif antigo and nome and antigo != nome:
            for tabela in ("doenca_cultura", "fungicida_registro_bloqueado"):
                conn.execute(f"UPDATE OR IGNORE {tabela} SET cultura = ? WHERE cultura = ?", (nome, antigo))
                conn.execute(f"DELETE FROM {tabela} WHERE cultura = ?", (antigo,))
            conn.execute("UPDATE farm_culturas SET cultura = ? WHERE cultura = ?", (nome, antigo))
        conn.execute(
            """
            INSERT INTO culturas (slot, nome) VALUES (?, ?)
            ON CONFLICT(slot) DO UPDATE SET nome = excluded.nome
            """,
            (slot, nome),
        )
    conn.commit()
    conn.close()
    return genuinamente_novos


def get_doenca_culturas():
    """chave: doenca_en -> set(culturas) -- matriz doenca x cultura (aba
    Doencas). Doenca ausente ou com set vazio nao e' filtrada por nenhuma
    cultura (sempre aparece)."""
    conn = get_db()
    rows = conn.execute("SELECT doenca_en, cultura FROM doenca_cultura").fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["doenca_en"], set()).add(r["cultura"])
    return result


def set_doenca_culturas(doenca_en, culturas):
    """Substitui o conjunto de culturas marcadas para aquela doenca."""
    conn = get_db()
    conn.execute("DELETE FROM doenca_cultura WHERE doenca_en = ?", (doenca_en,))
    for cultura in culturas:
        conn.execute("INSERT INTO doenca_cultura (doenca_en, cultura) VALUES (?, ?)", (doenca_en, cultura))
    conn.commit()
    conn.close()


_TABELAS_FUNGICIDA_DOENCA = (
    ("fungicida_overrides", "doenca"), ("fungicida_ordem", "doenca"),
    ("fungicida_registro_bloqueado", "doenca"), ("fungicida_nota_doenca", "doenca"),
    ("fungicida_importado_item", "doenca"), ("fungicida_monitoramento", "doenca"),
    ("fito_modelo_doenca", "doenca_en"), ("fito_inoculo_diario", "doenca_en"),
        ("fito_evento_infeccao", "doenca_en"), ("fito_indice_diario", "doenca_en"), ("fito_previsao_diaria", "doenca_en"), ("fito_acerto_resumo", "doenca_en"), ("fito_registro_campo", "doenca_en"), ("fito_alerta", "doenca_en"),
)


def _fito_modelo_fica_no_destino(conn, origem_en, destino_en):
    """Juntando doencas: se as duas tem modelo do motor, fica so' o do destino (senao uma versao da origem passaria
    pro destino e ele ficaria com duas versoes ativas)."""
    if conn.execute("SELECT 1 FROM fito_modelo_doenca WHERE doenca_en = ?", (destino_en,)).fetchone():
        conn.execute("DELETE FROM fito_modelo_doenca WHERE doenca_en = ?", (origem_en,))


def apelidos_de_doencas():
    """{origem_en: destino_en} das doencas fundidas (destino final, mesmo
    se o destino tambem foi fundido depois)."""
    conn = get_db()
    rows = conn.execute("SELECT origem_en, destino_en FROM doenca_fusoes").fetchall()
    conn.close()
    mapa = {r["origem_en"]: r["destino_en"] for r in rows}
    final = {}
    for origem in mapa:
        destino, vistos = mapa[origem], {origem}
        while destino in mapa and destino not in vistos:
            vistos.add(destino)
            destino = mapa[destino]
        final[origem] = destino
    return final


def get_fusoes_doencas():
    conn = get_db()
    rows = conn.execute("SELECT origem_en, destino_en, origem_pt, criado_em FROM doenca_fusoes ORDER BY criado_em DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fundir_doencas(origem_en, destino_en):
    """Junta a doenca `origem_en` na `destino_en` (Doenças/Culturas, pedido do
    Alan, 11/11/2026): fica o nome/culturas/fungicidas do destino; o que
    estiver vazio no destino vem da origem; culturas e paises somam; as
    anotacoes por fazenda passam pro destino (as duas, uma embaixo da outra,
    se ambas existirem); as leituras da origem passam a valer pro destino
    (`apelidos_de_doencas` -> `data_reader.definir_apelidos`). Guarda o que
    a origem tinha pra' `desfazer_fusao`."""
    conn = get_db()
    linhas = {r["display_name_en"]: dict(r) for r in conn.execute(
        f"SELECT {_DISEASE_INFO_COLUMNS} FROM disease_translations WHERE display_name_en IN (?, ?)", (origem_en, destino_en))}
    origem, destino = linhas.get(origem_en), linhas.get(destino_en)
    if not origem or not destino or origem_en == destino_en:
        conn.close()
        return False
    culturas = [r["cultura"] for r in conn.execute("SELECT cultura FROM doenca_cultura WHERE doenca_en = ?", (origem_en,))]
    paises = [r["country_code"] for r in conn.execute("SELECT country_code FROM doenca_pais WHERE doenca_en = ?", (origem_en,))]
    dados = {"linha": origem, "culturas": culturas, "paises": paises}
    for campo in ("nome_cientifico", "germ_temp_min", "germ_temp_max", "germ_ur_min", "germ_molhamento_horas"):
        if destino.get(campo) in (None, "") and origem.get(campo) not in (None, ""):
            conn.execute(f"UPDATE disease_translations SET {campo} = ? WHERE display_name_en = ?", (origem[campo], destino_en))
    _fito_modelo_fica_no_destino(conn, origem_en, destino_en)
    for tabela, coluna in (("doenca_cultura", "doenca_en"), ("doenca_pais", "doenca_en")) + _TABELAS_FUNGICIDA_DOENCA:
        conn.execute(f"UPDATE OR IGNORE {tabela} SET {coluna} = ? WHERE {coluna} = ?", (destino_en, origem_en))
        conn.execute(f"DELETE FROM {tabela} WHERE {coluna} = ?", (origem_en,))
    # Anotacoes por fazenda (guardadas pelo nome em portugues).
    nome_o, nome_d = origem["nome_pt"], destino["nome_pt"]
    if nome_o and nome_d and nome_o != nome_d:
        notas_d = {r["site_name"]: r["nota"] for r in conn.execute(
            "SELECT site_name, nota FROM recommendation_notes WHERE doenca = ?", (nome_d,))}
        for r in conn.execute("SELECT site_name, nota FROM recommendation_notes WHERE doenca = ?", (nome_o,)).fetchall():
            atual = (notas_d.get(r["site_name"]) or "").strip()
            nova = (r["nota"] or "").strip()
            texto = f"{atual}\n{nova}" if atual and nova and nova != atual else (atual or nova)
            conn.execute("INSERT INTO recommendation_notes (site_name, doenca, nota, updated_at) VALUES (?, ?, ?, ?)"
                         " ON CONFLICT(site_name, doenca) DO UPDATE SET nota = excluded.nota, updated_at = excluded.updated_at",
                         (r["site_name"], nome_d, texto, _agora_cuiaba()))
        conn.execute("DELETE FROM recommendation_notes WHERE doenca = ?", (nome_o,))
    conn.execute("DELETE FROM disease_translations WHERE display_name_en = ?", (origem_en,))
    # Quem ja' tinha sido fundido na origem passa a apontar pro destino.
    conn.execute("UPDATE doenca_fusoes SET destino_en = ? WHERE destino_en = ?", (destino_en, origem_en))
    conn.execute("INSERT OR REPLACE INTO doenca_fusoes (origem_en, destino_en, origem_pt, dados, criado_em) VALUES (?, ?, ?, ?, ?)",
                 (origem_en, destino_en, nome_o, json.dumps(dados, ensure_ascii=False), _agora_cuiaba()))
    conn.commit()
    conn.close()
    return True


def desfazer_fusao(origem_en):
    """Separa de novo: a doenca volta com nome, nome cientifico, germinacao,
    culturas e paises que tinha; as leituras dela voltam a ser dela. As
    anotacoes e fungicidas que foram pro destino ficam la'."""
    conn = get_db()
    row = conn.execute("SELECT dados FROM doenca_fusoes WHERE origem_en = ?", (origem_en,)).fetchone()
    if not row:
        conn.close()
        return False
    dados = json.loads(row["dados"] or "{}")
    linha = dados.get("linha") or {"display_name_en": origem_en, "nome_pt": origem_en}
    usados = {r[0].lower() for r in conn.execute("SELECT nome_pt FROM disease_translations")}
    nome = linha.get("nome_pt") or origem_en
    if nome.lower() in usados:
        nome = origem_en
    conn.execute(
        "INSERT OR REPLACE INTO disease_translations (display_name_en, nome_pt, nome_cientifico, germ_temp_min, germ_temp_max,"
        " germ_ur_min, germ_molhamento_horas, germ_agua_livre_inibe, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (origem_en, nome, linha.get("nome_cientifico"), linha.get("germ_temp_min"), linha.get("germ_temp_max"),
         linha.get("germ_ur_min"), linha.get("germ_molhamento_horas"), 1 if linha.get("germ_agua_livre_inibe") else 0, None))
    for c in dados.get("culturas") or []:
        conn.execute("INSERT OR IGNORE INTO doenca_cultura (doenca_en, cultura) VALUES (?, ?)", (origem_en, c))
    for pais in dados.get("paises") or []:
        conn.execute("INSERT OR IGNORE INTO doenca_pais (doenca_en, country_code) VALUES (?, ?)", (origem_en, pais))
    conn.execute("DELETE FROM doenca_fusoes WHERE origem_en = ?", (origem_en,))
    conn.commit()
    conn.close()
    return True


def get_doenca_paises():
    """chave: doenca_en -> set(nome do pais) -- matriz doenca x pais (aba
    Doencas), mesmo espirito de `get_doenca_culturas`: doenca ausente ou com
    set vazio nao e' filtrada por nenhum pais (sempre aparece na aba
    Graficos, mesmo com um pais especifico selecionado) -- usado pra
    melhorar a busca de produtos com registro por regiao sem esconder por
    engano uma doenca ainda nao classificada por pais. A coluna
    `country_code` guarda o NOME do pais (texto livre, ver
    `get_paises_doenca_slots`/`set_paises_doenca_slots`), nao mais o
    codigo ISO -- nome mantido por compatibilidade com dados ja salvos
    antes dessa mudanca."""
    conn = get_db()
    rows = conn.execute("SELECT doenca_en, country_code FROM doenca_pais").fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["doenca_en"], set()).add(r["country_code"])
    return result


def set_doenca_paises(doenca_en, paises):
    """Substitui o conjunto de paises (por NOME, ver `get_doenca_paises`)
    marcados para aquela doenca."""
    conn = get_db()
    conn.execute("DELETE FROM doenca_pais WHERE doenca_en = ?", (doenca_en,))
    for nome_pais in paises:
        conn.execute("INSERT INTO doenca_pais (doenca_en, country_code) VALUES (?, ?)", (doenca_en, nome_pais))
    conn.commit()
    conn.close()


def get_doenca_estados():
    """Estados (UF) onde a doenca aparece em Alertas, Recomendações e relatorios (pedido do Alan, 14/11/2026):
    {doenca_en: [UF]} so' das doencas com escolha gravada ([] = todos os estados)."""
    try:
        valor = json.loads(get_setting("doenca_estados") or "{}")
    except (TypeError, ValueError):
        valor = {}
    return {en: [u for u in ufs if isinstance(u, str)] for en, ufs in valor.items() if isinstance(ufs, list)}


def set_doenca_estados(doenca_en, ufs):
    atual = get_doenca_estados()
    atual[doenca_en] = sorted(set(ufs))
    set_setting("doenca_estados", json.dumps(atual))


def get_paises_doenca_slots():
    """Lista de 12 nomes de pais na ordem dos slots (com "" nos ainda nao
    preenchidos) -- editavel direto no cabecalho da matriz Doencas x Pais
    (aba Doencas), mesmo padrao de `get_culturas`. Nasce com os 12 paises
    de `countries.py` (ver seed em `init_db`), mas e' texto livre daqui
    em diante -- pode virar qualquer nome (inclusive um pais fora da
    America do Sul, fora do registro `countries.py`, se um dia a OneAgro
    vender pra outro continente), sem depender de fronteira/estacao de
    verdade cadastrada."""
    conn = get_db()
    rows = conn.execute("SELECT slot, nome FROM paises_doenca_slots ORDER BY slot").fetchall()
    conn.close()
    return [r["nome"] or "" for r in rows]


def set_paises_doenca_slots(nomes):
    """Substitui os 12 nomes (na ordem dos slots) -- mesma migracao de
    `set_culturas` quando e' so' um renomeio (slot que ja tinha nome
    recebe um nome diferente): atualiza `doenca_pais` do nome antigo pro
    novo em vez de perder a marcacao ja feita. So' essa tabela depende do
    nome de pais (ao contrario de cultura, pais nao tem registro de
    fungicida nem "Cultura atual" de fazenda amarrado a ele)."""
    antigos = get_paises_doenca_slots()
    conn = get_db()
    for slot, nome in enumerate(nomes[:12]):
        nome = (nome or "").strip()
        antigo = antigos[slot] if slot < len(antigos) else ""
        if antigo and nome and antigo != nome:
            conn.execute("UPDATE OR IGNORE doenca_pais SET country_code = ? WHERE country_code = ?", (nome, antigo))
            conn.execute("DELETE FROM doenca_pais WHERE country_code = ?", (antigo,))
        conn.execute(
            """
            INSERT INTO paises_doenca_slots (slot, nome) VALUES (?, ?)
            ON CONFLICT(slot) DO UPDATE SET nome = excluded.nome
            """,
            (slot, nome),
        )
    conn.commit()
    conn.close()


def get_all_recommendation_notes():
    conn = get_db()
    rows = conn.execute("SELECT site_name, doenca, nota FROM recommendation_notes").fetchall()
    conn.close()
    return {(r["site_name"], r["doenca"]): r["nota"] for r in rows}


def save_recommendation_note(site_name, doenca, nota):
    conn = get_db()
    conn.execute(
        """
        INSERT INTO recommendation_notes (site_name, doenca, nota, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(site_name, doenca) DO UPDATE SET nota = excluded.nota, updated_at = excluded.updated_at
        """,
        (site_name, doenca, nota, _agora_cuiaba()),
    )
    conn.commit()
    conn.close()


def get_all_site_climate_notes():
    """{site_name: nota} -- anotacao livre por ponto (hoje so' usada pelos
    pontos "so clima" da aba Alertas Clima, ver `app.alertas_clima`),
    replicada no relatorio de texto/PDF desse ponto. So' entra no dict
    quem tem nota preenchida (string vazia == sem entrada)."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, nota FROM site_climate_notes").fetchall()
    conn.close()
    return {r["site_name"]: r["nota"] for r in rows if r["nota"]}


def get_site_climate_note(site_name):
    return get_all_site_climate_notes().get(site_name, "")


def set_site_climate_note(site_name, nota):
    """Substitui a anotacao do ponto -- nota vazia apaga a linha (mesma
    semantica de `set_weather_station_override` pro valor "vazio")."""
    nota = (nota or "").strip()
    conn = get_db()
    if nota:
        conn.execute(
            """
            INSERT INTO site_climate_notes (site_name, nota, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(site_name) DO UPDATE SET nota = excluded.nota, updated_at = excluded.updated_at
            """,
            (site_name, nota, _agora_cuiaba()),
        )
    else:
        conn.execute("DELETE FROM site_climate_notes WHERE site_name = ?", (site_name,))
    conn.commit()
    conn.close()


def sync_sites(site_names):
    """Garante que a tabela sites tenha uma linha para cada fazenda do CSV.
    Retorna os nomes que eram novos (ainda nao estavam na tabela) -- usado
    pra aplicar o agendamento padrao de WhatsApp so' nessas, sem
    sobrescrever fazenda ja conhecida (ver `seed_default_whatsapp_schedule`,
    chamado pelo `@app.before_request` em app.py com o retorno daqui)."""
    conn = get_db()
    existentes = {r["site_name"] for r in conn.execute("SELECT site_name FROM sites")}
    novos = [name for name in site_names if name not in existentes]
    # So' grava fazenda nova -- roda em toda requisicao; antes fazia um
    # INSERT por fazenda (e um commit) a cada pagina aberta, a toa.
    for name in novos:
        conn.execute("INSERT OR IGNORE INTO sites (site_name) VALUES (?)", (name,))
    if novos:
        conn.commit()
    conn.close()
    return novos


# Agenda padrao de envio automatico de WhatsApp pra fazenda nova (real,
# importada do BioScout, ou virtual/estimada) -- Texto Seg/Qua/Sex, PDF so'
# Sex, definido pelo usuario como o padrao adotado a partir de 28/08/2026.
WHATSAPP_DIAS_PADRAO_TEXTO = {0, 2, 4}
WHATSAPP_DIAS_PADRAO_PDF = {4}

# Horario sugerido de envio automatico pra fazenda que ainda nao tem
# nenhum horario customizado -- comeca as 5h30 (depois da leitura de clima
# das 04:45, ver weather_forecast.HORARIOS_LEITURA), espalhado de poucos
# minutos por fazenda (nunca no MESMO minuto), pedido explicito do
# usuario pra reduzir a chance de varias fazendas caindo juntas na fila
# sequencial do whatsapp-bridge (ver `_run_scheduled_whatsapp_sends`/
# MIN_DELAY_MS em whatsapp-bridge/index.js). So' um PONTO DE PARTIDA --
# a pessoa pode trocar quando quiser na aba Fazendas, e trocar NUNCA e'
# sobrescrito de volta por essa sugestao (ver `_seed_horario_sugerido`).
HORARIO_SUGERIDO_INICIAL_MINUTOS = 5 * 60 + 30
HORARIO_SUGERIDO_INTERVALO_MINUTOS = 3


def _proximo_horario_sugerido(conn):
    """(hora, minuto) do proximo slot sugerido -- conta quantas fazendas
    ja tem QUALQUER linha em `whatsapp_schedule_horarios` (customizada a
    mao ou ja sugerida antes) e usa esse numero como indice do slot
    seguinte, a partir de `HORARIO_SUGERIDO_INICIAL_MINUTOS` (5h30). Usa a
    MESMA conexao/transacao de quem chamou (sem abrir/commitar sozinha)
    -- assim, dentro de um loop que vai inserindo uma fazenda de cada
    vez (ver `_sugerir_horarios_fazendas_existentes`), cada nova
    contagem ja' enxerga as linhas inseridas nas iteracoes anteriores do
    MESMO loop, garantindo slots sempre diferentes."""
    indice = conn.execute("SELECT COUNT(*) FROM whatsapp_schedule_horarios").fetchone()[0]
    total_minutos = HORARIO_SUGERIDO_INICIAL_MINUTOS + indice * HORARIO_SUGERIDO_INTERVALO_MINUTOS
    return (total_minutos // 60) % 24, total_minutos % 60


def _seed_horario_sugerido(conn, site_name):
    """Aplica o proximo horario sugerido (mesmo pra texto e pra PDF,
    ver `_proximo_horario_sugerido`) pra essa fazenda -- SO' se ela
    ainda nao tiver nenhuma linha em `whatsapp_schedule_horarios`
    (nunca sobrescreve um horario ja customizado, seja a mao ou por uma
    sugestao anterior) E SO' se tiver pelo menos um dia marcado (texto
    OU pdf, ver `whatsapp_schedule`/`whatsapp_schedule_pdf`) -- pedido
    explicito do usuario: nao faz sentido sugerir horario pra uma
    fazenda que nunca vai mandar nada de qualquer jeito (sem nenhum dia
    marcado, o agendador nunca dispara pra ela, ver
    `app._run_scheduled_whatsapp_sends`). Mesma conexao/transacao de
    quem chamou."""
    ja_tem = conn.execute(
        "SELECT 1 FROM whatsapp_schedule_horarios WHERE site_name = ?", (site_name,)
    ).fetchone()
    if ja_tem:
        return
    tem_dia_marcado = conn.execute(
        """
        SELECT 1 FROM whatsapp_schedule WHERE site_name = ?
        UNION SELECT 1 FROM whatsapp_schedule_pdf WHERE site_name = ?
        """,
        (site_name, site_name),
    ).fetchone()
    if not tem_dia_marcado:
        return
    hora, minuto = _proximo_horario_sugerido(conn)
    conn.execute(
        """
        INSERT INTO whatsapp_schedule_horarios (site_name, hora_texto, minuto_texto, hora_pdf, minuto_pdf)
        VALUES (?, ?, ?, ?, ?)
        """,
        (site_name, hora, minuto, hora, minuto),
    )


def _sugerir_horarios_fazendas_existentes(conn):
    """Aplica o horario sugerido pra TODA fazenda que ainda nao tem
    nenhum horario customizado -- roda em toda subida do app (ver
    init_db), mas so' tem efeito de verdade a primeira vez: depois que
    uma fazenda ganha sua linha em `whatsapp_schedule_horarios` (por
    essa funcao ou por uma edicao manual), as proximas subidas nao acham
    mais nada pra fazer nela. Pedido explicito do usuario: sugerir
    horario, de uma vez so', pra todas as fazendas que ainda estao no
    horario padrao antigo (7h fixo, nunca customizado). Ordem por `id`
    (ordem de criacao/importacao) -- estavel entre subidas, entao o
    espalhamento nao muda de fazenda em fazenda a cada deploy."""
    sites = conn.execute("SELECT site_name FROM sites ORDER BY id").fetchall()
    for row in sites:
        _seed_horario_sugerido(conn, row["site_name"])


def seed_default_whatsapp_schedule(site_name):
    """Aplica a agenda padrao (dias) e o horario SUGERIDO (ver
    `_seed_horario_sugerido`) pra uma fazenda -- so' deve ser chamada na
    primeira vez que ela aparece (fazenda nova), nunca pra sobrescrever
    uma que a pessoa ja configurou diferente. O horario e' so' uma
    sugestao inicial (usuario pode trocar a qualquer momento na aba
    Fazendas)."""
    set_whatsapp_days(site_name, WHATSAPP_DIAS_PADRAO_TEXTO)
    set_whatsapp_days_pdf(site_name, WHATSAPP_DIAS_PADRAO_PDF)
    conn = get_db()
    try:
        _seed_horario_sugerido(conn, site_name)
        conn.commit()
    finally:
        conn.close()


def fazendas_existentes():
    """Nomes das fazendas que existem HOJE: as do BioScout (sites.csv da ultima
    busca) + as estimadas/so' clima. A tabela `sites` nunca perde linha
    (`sync_sites` so' adiciona), entao fazenda apagada no BioScout ficava nas
    telas de permissao (pedido do Alan, 18/11/2026). None = sem lista do
    BioScout ainda (nao filtra, pra nao sumir com tudo)."""
    try:
        reais = set(data_reader.read_sites())
    except (FileNotFoundError, OSError):
        return None
    if not reais:
        return None
    return reais | virtual_farm_site_names()


def _so_existentes(nomes_ou_linhas, chave=None):
    existentes = fazendas_existentes()
    if existentes is None:
        return list(nomes_ou_linhas)
    return [x for x in nomes_ou_linhas if (x[chave] if chave else x) in existentes]


def get_all_sites():
    """So' fazenda ATIVA (ver `set_site_ativo`) e que ainda existe
    (`fazendas_existentes`) -- usada pelas telas de permissao
    (admin_user_permissions/reports/subordinados, admin_users) e pelo Excel
    exportado, entao uma fazenda desativada ou apagada tambem some dali."""
    conn = get_db()
    rows = conn.execute("SELECT id, site_name FROM sites WHERE ativo = 1 ORDER BY site_name").fetchall()
    conn.close()
    return _so_existentes(rows, "site_name")


@_cache_requisicao
def get_deactivated_site_names():
    """Nomes das fazendas (reais ou virtuais) marcadas como desativadas
    -- usado pra subtrair de qualquer lista de fazendas montada direto
    do CSV (`data_reader.read_sites()`), ja que `sync_sites` so' ADICIONA
    fazenda nova na tabela `sites` e nunca remove, entao uma fazenda
    real continuaria voltando sozinha se a exclusao fosse so' um
    DELETE."""
    conn = get_db()
    rows = conn.execute("SELECT site_name FROM sites WHERE ativo = 0").fetchall()
    conn.close()
    return {r["site_name"] for r in rows}


def set_site_ativo(site_name, ativo):
    """Ativa/desativa uma fazenda (real ou virtual) -- toda fazenda ja
    tem linha em `sites` no momento em que aparece em qualquer tela (ver
    `sync_sites`/`create_virtual_farm`), entao o UPDATE sempre encontra
    a linha."""
    conn = get_db()
    conn.execute("UPDATE sites SET ativo = ? WHERE site_name = ?", (1 if ativo else 0, site_name))
    conn.commit()
    conn.close()


@_cache_requisicao
def get_all_virtual_farms():
    """Lista de fazendas virtuais/estimadas (ver `virtual_farms.py`) --
    cada uma vira `{"site_name", "nome", "lat", "lon", "raio_km",
    "criado_em", "criado_por", "tipo"}` ('doenca' interpola concentracao
    via IDW, como sempre; 'clima' e' so' referencia de clima pro
    cliente)."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM virtual_farms ORDER BY nome").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_pontos_estudo():
    """Pontos "Estudo de viabilidade" do Mapas de Estudo (pedido do Alan,
    12/11/2026): so' marcacao pra projeto de venda de estacao -- nao viram
    fazenda, nao aparecem em nenhuma outra tela."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM pontos_estudo ORDER BY nome COLLATE NOCASE").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_ponto_estudo(ponto_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM pontos_estudo WHERE id = ?", (ponto_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def criar_ponto_estudo(nome, lat, lon, raio_km, country_code="BR", criado_por=None, grupo_economico=None):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO pontos_estudo (nome, lat, lon, raio_km, country_code, criado_em, criado_por, grupo_economico) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (nome, lat, lon, raio_km, country_code, _agora_cuiaba(), criado_por, grupo_economico),
    )
    conn.commit()
    novo_id = cur.lastrowid
    conn.close()
    return novo_id


def atualizar_ponto_estudo(ponto_id, nome, lat, lon, raio_km, country_code="BR", grupo_economico=None):
    conn = get_db()
    conn.execute(
        "UPDATE pontos_estudo SET nome = ?, lat = ?, lon = ?, raio_km = ?, country_code = ?, grupo_economico = ? WHERE id = ?",
        (nome, lat, lon, raio_km, country_code, grupo_economico, ponto_id),
    )
    conn.commit()
    conn.close()


def excluir_ponto_estudo(ponto_id):
    conn = get_db()
    conn.execute("DELETE FROM pontos_estudo WHERE id = ?", (ponto_id,))
    conn.commit()
    conn.close()


def virtual_farm_site_names():
    """Conjunto com o site_name de toda fazenda virtual/estimada -- usado
    pra saber rapido, numa lista de fazendas (real ou nao), quais sao
    estimadas, sem precisar checar prefixo/sufixo do nome (o nome de uma
    fazenda virtual e' livre, ver `create_virtual_farm`)."""
    return {vf["site_name"] for vf in get_all_virtual_farms()}


def get_virtual_farm(site_name):
    """Uma fazenda virtual pelo site_name, ou None se nao for uma
    (inclusive se `site_name` for de uma fazenda real)."""
    conn = get_db()
    row = conn.execute("SELECT * FROM virtual_farms WHERE site_name = ?", (site_name,)).fetchone()
    conn.close()
    return dict(row) if row else None


# Tabelas que guardam dado POR site_name de fazenda virtual -- usado
# tanto por `update_virtual_farm` (rename) quanto pela migracao de nome
# dos pontos "so clima" em `init_db` (ver `_virtual_farm_site_name`).
_VIRTUAL_FARM_RENAME_TABLES = (
    "sites", "recommendation_notes", "whatsapp_schedule", "whatsapp_schedule_pdf",
    "farm_produtos", "farm_plantio", "farm_aplicacoes", "farm_espacamento_plantio",
    "farm_culturas", "weather_station_overrides", "farm_ndvi_area", "farm_ndvi_car", "farm_ndvi_historico",
    "site_country_overrides", "site_climate_notes", "ndvi_agendamento", "ndvi_whatsapp_ativos",
    "whatsapp_schedule_horarios", "site_solo_cache", "cliente_pontos", "planos_fazenda", "fazendas_dados",
    "fito_site_clima", "fito_inoculo_diario", "fito_evento_infeccao", "fito_indice_diario",
    "fito_previsao_diaria", "fito_acerto_resumo", "fito_registro_campo", "fito_alerta",
)


def _virtual_farm_site_name(nome, tipo):
    """site_name (chave primaria em varias tabelas) de uma fazenda
    virtual/estimada, a partir do nome digitado e do tipo. 'doenca'
    (padrao) vira '"{nome}" - OneAgro' -- parecido com o das fazendas
    reais ("OneAgro - X"), mas na ordem invertida e entre aspas, pra dar
    pra notar de relance que foi criada aqui dentro, nao importada do
    BioScout. 'clima' (ponto so' de referencia de clima, sem doenca) vira
    '{nome} - Clima - OneAgro' -- SEM aspas, com "Clima" no meio -- padrao
    proprio pedido pelo usuario, pra distinguir de relance E pra poder
    filtrar esses pontos fora da aba Fazendas (ver `fazendas()`, que so'
    lista fazenda real + virtual tipo 'doenca')."""
    nome = nome.strip().replace('"', "")
    if tipo == "clima":
        return f"{nome} - Clima - OneAgro"
    return f'"{nome}" - OneAgro'


def create_virtual_farm(nome, lat, lon, raio_km, criado_por=None, country_code="BR", tipo="doenca"):
    """Cria uma fazenda virtual/estimada -- `site_name` vem de
    `_virtual_farm_site_name` (formato depende de `tipo`: 'doenca'
    interpola concentracao via IDW, 'clima' e' so' referencia de clima
    pro cliente, ver `get_all_virtual_farms`). Levanta
    sqlite3.IntegrityError se ja existir uma fazenda com esse nome+tipo
    (nome precisa ser unico dentro do mesmo site_name resultante).
    Tambem registra o site_name na tabela `sites`, pra poder aparecer na
    tela de permissoes igual uma fazenda de verdade, e o pais em
    `site_country_overrides` (mesma tabela usada pela fazenda real, aba
    Fazendas > Pais). Retorna o site_name criado."""
    nome = nome.strip().replace('"', "")
    site_name = _virtual_farm_site_name(nome, tipo)
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO virtual_farms (site_name, nome, lat, lon, raio_km, criado_em, criado_por, tipo)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (site_name, nome, lat, lon, raio_km, _agora_cuiaba(), criado_por, tipo),
        )
        conn.execute("INSERT OR IGNORE INTO sites (site_name) VALUES (?)", (site_name,))
        conn.commit()
    finally:
        conn.close()
    seed_default_whatsapp_schedule(site_name)
    set_site_country(site_name, country_code)
    return site_name


def update_virtual_farm(site_name, nome, lat, lon, raio_km, country_code="BR", tipo="doenca"):
    """Atualiza nome/coordenada/raio/pais/tipo de uma fazenda virtual/estimada.
    Se o nome OU o tipo mudar, o site_name muda junto (mesmo padrao de
    `create_virtual_farm`, ver `_virtual_farm_site_name`) -- nesse caso
    propaga o novo site_name pra todas as tabelas que guardam dado por
    fazenda (sites, anotacoes, agenda de WhatsApp, produtos, plantio,
    aplicacoes, cultura), pra nao perder o que ja tinha sido cadastrado
    pra ela. Levanta sqlite3.IntegrityError se o novo nome ja for de
    outra fazenda virtual. Retorna o site_name final (igual ao antigo se
    nome e tipo nao mudaram)."""
    nome = nome.strip().replace('"', "")
    novo_site_name = _virtual_farm_site_name(nome, tipo)
    conn = get_db()
    if novo_site_name != site_name:
        ja_existe = conn.execute(
            "SELECT 1 FROM virtual_farms WHERE site_name = ?", (novo_site_name,)
        ).fetchone()
        if ja_existe:
            conn.close()
            raise sqlite3.IntegrityError(f"Ja existe uma fazenda virtual chamada '{nome}'")
    conn.execute(
        "UPDATE virtual_farms SET site_name=?, nome=?, lat=?, lon=?, raio_km=?, tipo=? WHERE site_name=?",
        (novo_site_name, nome, lat, lon, raio_km, tipo, site_name),
    )
    if novo_site_name != site_name:
        for tabela in _VIRTUAL_FARM_RENAME_TABLES:
            conn.execute(f"UPDATE {tabela} SET site_name=? WHERE site_name=?", (novo_site_name, site_name))
    conn.commit()
    conn.close()
    set_site_country(novo_site_name, country_code)
    return novo_site_name


def delete_virtual_farm(site_name):
    """Apaga a fazenda virtual e tudo que foi cadastrado pra ela (mesmas
    tabelas usadas por uma fazenda de verdade -- permissoes, agenda de
    WhatsApp, produtos, anotacoes, etc.), ja que ela so existe dentro
    deste app (nao vem do CSV do BioScout, entao nao ha por que manter
    resíduo depois de excluida)."""
    conn = get_db()
    conn.execute("DELETE FROM virtual_farms WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM planos_fazenda WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fazendas_dados WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM sites WHERE site_name = ?", (site_name,))  # cascade cuida das permissoes
    conn.execute("DELETE FROM recommendation_notes WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM whatsapp_schedule WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM whatsapp_schedule_pdf WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_produtos WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_plantio WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_aplicacoes WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_espacamento_plantio WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_culturas WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_site_clima WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_inoculo_diario WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_evento_infeccao WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_indice_diario WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_previsao_diaria WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_acerto_resumo WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_registro_campo WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM fito_alerta WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM weather_station_overrides WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_ndvi_area WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_ndvi_car WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM farm_ndvi_historico WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM site_country_overrides WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM site_climate_notes WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM ndvi_agendamento WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM ndvi_whatsapp_ativos WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM whatsapp_schedule_horarios WHERE site_name = ?", (site_name,))
    conn.execute("DELETE FROM site_solo_cache WHERE site_name = ?", (site_name,))
    conn.commit()
    conn.close()


def get_user_by_username(username):
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    conn.close()
    return row


def get_user_by_id(user_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    return row


def get_all_users(com_clientes=False):
    """Master primeiro, depois Administrador, depois Usuario (cada grupo em
    ordem alfabetica) -- pedido explicito do usuario, pra quem administra
    o site aparecer sempre no topo da aba Usuarios. Clientes do app
    (`is_cliente`) so' com `com_clientes` (aba Usuarios, pedido do Alan,
    10/11/2026), depois de todos."""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, username, is_admin, is_master, is_cliente, email, telefone, whatsapp_pausado, dados_desde FROM users"
        + ("" if com_clientes else " WHERE is_cliente = 0")
        + " ORDER BY is_cliente, is_master DESC, is_admin DESC, username COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return rows


def contatos_para_envio():
    """Usuarios (equipe e clientes) e subordinados com celular -- lista do "+ Outros usuários" do envio
    manual de WhatsApp (pedido do Alan, 13/11/2026). [{chave, nome, telefone}], chave "u:<id>"/"s:<id>"."""
    conn = get_db()
    usuarios = conn.execute(
        "SELECT id, username, telefone FROM users WHERE telefone IS NOT NULL AND telefone != '' ORDER BY username COLLATE NOCASE"
    ).fetchall()
    subs = conn.execute(
        "SELECT s.id, s.nome, s.telefone, u.username AS dono FROM subordinados s LEFT JOIN users u ON u.id = s.owner_user_id "
        "WHERE s.telefone IS NOT NULL AND s.telefone != '' ORDER BY s.nome COLLATE NOCASE"
    ).fetchall()
    conn.close()
    lista = [{"chave": f"u:{r['id']}", "nome": r["username"], "telefone": r["telefone"]} for r in usuarios]
    lista += [{"chave": f"s:{r['id']}", "nome": f"{r['nome']} (de {r['dono'] or '-'})", "telefone": r["telefone"]} for r in subs]
    return lista


MASTER_PRINCIPAL = "Alan Mauro"  # sempre Master; unico que designa quem mais e' Master

DEFAULT_PASSWORD = "Oneagro01!"  # senha de todo usuario novo, e pra onde o botao "Redefinir senha" volta


def create_user(username, password, is_admin=False, email="", telefone="", is_master=False, password_hash=None):
    is_master = is_master or username == MASTER_PRINCIPAL
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO users (username, password_hash, is_admin, is_master, email, telefone) VALUES (?, ?, ?, ?, ?, ?)",
            (username, password_hash or generate_password_hash(password), 1 if (is_admin or is_master) else 0,
             1 if is_master else 0, email, telefone),
        )
        conn.commit()
    finally:
        conn.close()


def get_site_whatsapp_recipients(site_name):
    """Todo usuario (e subordinado) que deve receber os relatorios de
    WhatsApp daquela fazenda -- uma fazenda pode ter varios numeros, a
    lista e' gerada a partir de dois cadastros: usuario (so entra quem
    tiver aquela fazenda marcada na coluna "Receber relatorios", aba
    Usuarios -- `user_report_permissions`, uma escolha independente do
    acesso normal a fazenda) e subordinado (contato leve ligado a um
    usuario "dono", aba Usuarios > Subordinados --
    `subordinado_report_permissions`). Em ambos os casos so entra quem ja
    tenha telefone cadastrado E nao esteja com `whatsapp_pausado` ativo
    (pedido explicito do usuario -- pausa TODAS as fazendas de uma vez,
    sem apagar as marcacoes individuais de "Receber relatorios", ver
    `set_user_whatsapp_pausado`/`set_subordinado_whatsapp_pausado`). Nao
    depende de ser admin nem de ter acesso pra VER a fazenda -- sao
    coisas separadas de proposito. `tipo` ('user' ou 'subordinado')
    deixa quem le' saber qual dos dois cadastros gerou aquela linha --
    ex.: pra' distinguir na tela quem pode ser editado direto ali (user)
    de quem so' pode ser editado na tela do dono (subordinado)."""
    conn = get_db()
    rows = conn.execute(
        """
        SELECT username, telefone, tipo FROM (
            SELECT DISTINCT u.username AS username, u.telefone AS telefone, 'user' AS tipo
            FROM users u
            JOIN user_report_permissions r ON r.user_id = u.id
            JOIN sites s ON s.id = r.site_id
            WHERE s.site_name = ?
              AND u.telefone IS NOT NULL AND u.telefone != ''
              AND u.whatsapp_pausado = 0
            UNION
            SELECT DISTINCT sub.nome AS username, sub.telefone AS telefone, 'subordinado' AS tipo
            FROM subordinados sub
            JOIN subordinado_report_permissions sr ON sr.subordinado_id = sub.id
            JOIN sites s ON s.id = sr.site_id
            WHERE s.site_name = ?
              AND sub.telefone IS NOT NULL AND sub.telefone != ''
              AND sub.whatsapp_pausado = 0
        )
        ORDER BY username
        """,
        (site_name, site_name),
    ).fetchall()
    conn.close()
    return rows


def get_all_sites_whatsapp_recipients():
    """Versao em lote de `get_site_whatsapp_recipients`, pra telas que
    precisam do destinatario de TODAS as fazendas (Recomendacoes, relatorio
    admin de WhatsApp) -- uma unica consulta em vez de uma por fazenda.
    Retorna {site_name: [sqlite3.Row(username, telefone, tipo), ...]}
    (`tipo` -- ver docstring de `get_site_whatsapp_recipients`)."""
    conn = get_db()
    rows = conn.execute(
        """
        SELECT site_name, username, telefone, tipo FROM (
            SELECT DISTINCT s.site_name AS site_name, u.username AS username, u.telefone AS telefone, 'user' AS tipo
            FROM users u
            JOIN user_report_permissions r ON r.user_id = u.id
            JOIN sites s ON s.id = r.site_id
            WHERE u.telefone IS NOT NULL AND u.telefone != '' AND u.whatsapp_pausado = 0
            UNION
            SELECT DISTINCT s.site_name AS site_name, sub.nome AS username, sub.telefone AS telefone, 'subordinado' AS tipo
            FROM subordinados sub
            JOIN subordinado_report_permissions sr ON sr.subordinado_id = sub.id
            JOIN sites s ON s.id = sr.site_id
            WHERE sub.telefone IS NOT NULL AND sub.telefone != '' AND sub.whatsapp_pausado = 0
        )
        ORDER BY site_name, username
        """
    ).fetchall()
    conn.close()
    por_site = {}
    for r in rows:
        por_site.setdefault(r["site_name"], []).append(r)
    return por_site


def get_all_whatsapp_gerenciamento():
    """Junta, numa unica chamada, tudo que a pagina "WhatsApp" (central
    de agenda/destinatarios, ver `app.whatsapp_gerenciamento`) precisa
    mostrar por fazenda: dias de texto, dias de PDF, horario de
    texto/PDF, agendamento de NDVI e destinatarios -- so' zipa os 5
    `get_all_*` que ja existiam (nenhum e' recalculado, cada um
    continua sendo a fonte de verdade usada tambem pelo agendador
    (`app._run_scheduled_whatsapp_sends`/`_run_scheduled_ndvi_sends`) e
    pelas paginas Fazendas/NDVI, que NAO usam esta funcao -- ela e' so'
    pra' tela nova, pra nao arriscar mudar o comportamento das duas
    paginas que ja existiam). Retorna {site_name: {"dias_texto": set,
    "dias_pdf": set, "horarios": {...}, "ndvi": {...} ou None,
    "destinatarios": [...], "user_ids_recebendo": set}} -- SO' pras
    fazendas que ja tem alguma customizacao/destinatario; quem chama
    ainda precisa aplicar o default (mesmo fallback que `fazendas()`/
    `ndvi()` ja fazem hoje) pra' fazenda sem nada configurado ainda,
    ja que essa funcao nao conhece a lista completa de fazendas (isso
    e' responsabilidade de quem itera, igual `fazendas()` ja faz)."""
    dias_texto = get_all_whatsapp_days()
    dias_pdf = get_all_whatsapp_days_pdf()
    horarios = get_all_whatsapp_schedule_horarios()
    ndvi_agendamentos = get_all_ndvi_agendamentos()
    destinatarios = get_all_sites_whatsapp_recipients()
    user_ids_por_site = get_all_sites_report_user_ids()
    hora_default = get_whatsapp_send_hour()

    sites = (
        set(dias_texto) | set(dias_pdf) | set(horarios) | set(ndvi_agendamentos)
        | set(destinatarios) | set(user_ids_por_site)
    )
    resultado = {}
    for site in sites:
        resultado[site] = {
            "dias_texto": dias_texto.get(site, set()),
            "dias_pdf": dias_pdf.get(site, set()),
            "horarios": horarios.get(site) or {
                "texto": hora_default, "texto_min": 0, "pdf": hora_default, "pdf_min": 0,
            },
            "ndvi": ndvi_agendamentos.get(site),
            "destinatarios": destinatarios.get(site, []),
            "user_ids_recebendo": user_ids_por_site.get(site, set()),
        }
    return resultado


def get_all_sites_report_user_ids():
    """{site_name: {user_id, ...}} -- so' os USUARIOS (nao subordinados)
    marcados em "Receber relatorios" pra' cada fazenda, independente de
    telefone/pausa (ao contrario de `get_all_sites_whatsapp_recipients`,
    que so' traz quem REALMENTE recebe agora). Usado pra' pre-marcar o
    seletor de destinatarios na tela "WhatsApp"
    (`app.whatsapp_gerenciamento`) -- precisa do `user_id` (nao so' o
    nome) pra' casar com o checkbox de cada usuario."""
    conn = get_db()
    rows = conn.execute(
        "SELECT s.site_name AS site_name, r.user_id AS user_id "
        "FROM user_report_permissions r JOIN sites s ON s.id = r.site_id"
    ).fetchall()
    conn.close()
    por_site = {}
    for r in rows:
        por_site.setdefault(r["site_name"], set()).add(r["user_id"])
    return por_site


def clientes_por_site():
    """{site_name da fazenda estimada: usuario do cliente dono da lavoura}."""
    conn = get_db()
    rows = conn.execute(
        "SELECT p.site_name, u.username FROM cliente_pontos p JOIN users u ON u.id = p.user_id"
        " WHERE p.site_name IS NOT NULL").fetchall()
    conn.close()
    return {r["site_name"]: r["username"] for r in rows}


@_cache_requisicao
def donos_das_fazendas_clientes():
    """{site_name da fazenda estimada: user_id do cliente dono}."""
    conn = get_db()
    rows = conn.execute("SELECT site_name, user_id FROM cliente_pontos WHERE site_name IS NOT NULL").fetchall()
    conn.close()
    return {r["site_name"]: r["user_id"] for r in rows}


def dono_da_fazenda_cliente(site_name):
    """user_id do cliente dono da fazenda estimada (ou None)."""
    if not site_name:
        return None
    conn = get_db()
    row = conn.execute("SELECT user_id FROM cliente_pontos WHERE site_name = ? LIMIT 1", (site_name,)).fetchone()
    conn.close()
    return row["user_id"] if row else None


def sites_de_clientes():
    """Fazendas estimadas criadas pelas lavouras dos clientes do app (plano)."""
    conn = get_db()
    nomes = {r["site_name"] for r in conn.execute(
        "SELECT site_name FROM cliente_pontos WHERE site_name IS NOT NULL AND COALESCE(vinculada, 0) = 0").fetchall()}
    conn.close()
    return nomes


def delete_user(user_id):
    conn = get_db()
    # Fazendas estimadas criadas pras lavouras do cliente saem junto com ele.
    sites = [r["site_name"] for r in conn.execute(
        "SELECT site_name FROM cliente_pontos WHERE user_id = ? AND site_name IS NOT NULL AND COALESCE(vinculada, 0) = 0",
        (user_id,)).fetchall()]
    conn.close()
    for site_name in sites:
        if get_virtual_farm(site_name):
            delete_virtual_farm(site_name)
    conn = get_db()
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    # Conta excluida sai tambem de Novos cadastros (pedido do Alan, 01/11/2026).
    conn.execute("DELETE FROM solicitacoes_acesso WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def set_user_whatsapp_pausado(user_id, pausado):
    """Pausa/retoma o recebimento de WhatsApp desse usuario em TODAS as
    fazendas de uma vez (`get_site_whatsapp_recipients` passa a ignorar
    ele enquanto pausado) -- sem apagar as marcacoes individuais de
    "Receber relatorios" (`user_report_permissions`), que continuam
    intactas pra' quando ele voltar a receber."""
    conn = get_db()
    conn.execute("UPDATE users SET whatsapp_pausado = ? WHERE id = ?", (1 if pausado else 0, user_id))
    conn.commit()
    conn.close()


def set_user_password(user_id, password):
    conn = get_db()
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (generate_password_hash(password), user_id),
    )
    conn.commit()
    conn.close()


def set_user_temp_password(user_id, senha_temporaria, validade_minutos=30):
    """Senha de "esqueci a senha" (aba de login > Esqueci minha senha) --
    guardada em colunas SEPARADAS de `password_hash` de proposito: a
    senha de verdade do usuario continua valendo normalmente ate' essa
    temporaria ser de fato usada pra logar (`app.login`, que so' cai pra
    comparar com ela se a senha normal nao bater) ou expirar sozinha.
    Isso evita que pedir "esqueci a senha" pro username de outra pessoa
    derrube o acesso dela na hora -- so' manda uma mensagem de WhatsApp
    indesejada, que ela pode ignorar."""
    conn = get_db()
    expira_em = (datetime.now() + timedelta(minutes=validade_minutos)).isoformat()
    conn.execute(
        "UPDATE users SET temp_password_hash = ?, temp_password_expires_at = ? WHERE id = ?",
        (generate_password_hash(senha_temporaria), expira_em, user_id),
    )
    conn.commit()
    conn.close()


def clear_user_temp_password(user_id):
    """Apaga a senha temporaria -- chamado assim que ela e' usada pra
    logar com sucesso (`app.login`), garantindo uso unico (nao da' pra
    logar duas vezes com a mesma temporaria)."""
    conn = get_db()
    conn.execute(
        "UPDATE users SET temp_password_hash = NULL, temp_password_expires_at = NULL WHERE id = ?",
        (user_id,),
    )
    conn.commit()
    conn.close()


def dados_desde_por_usuario():
    """{user_id: "AAAA-MM-DD"} de quem tem "Ver dados a partir de" (Gerenciar Clientes)."""
    conn = get_db()
    rows = conn.execute("SELECT id, dados_desde FROM users WHERE dados_desde IS NOT NULL AND dados_desde != ''").fetchall()
    conn.close()
    return {r["id"]: r["dados_desde"] for r in rows}


def set_user_dados_desde(user_id, data_iso):
    conn = get_db()
    conn.execute("UPDATE users SET dados_desde = ? WHERE id = ?", (data_iso or None, user_id))
    conn.commit()
    conn.close()


def set_user_contato(user_id, email, telefone, is_admin=None, is_master=False):
    """Edita email/telefone (e opcionalmente o nivel de acesso) de um
    usuario ja existente -- usuarios criados antes desse campo existir
    (ou com dado errado) ficam sem jeito de corrigir sem isso."""
    conn = get_db()
    if is_admin is None:
        conn.execute(
            "UPDATE users SET email = ?, telefone = ? WHERE id = ?",
            (email, telefone, user_id),
        )
    else:
        conn.execute(
            "UPDATE users SET email = ?, telefone = ?, is_admin = ?, is_master = ? WHERE id = ?",
            (email, telefone, 1 if (is_admin or is_master) else 0, 1 if is_master else 0, user_id),
        )
    conn.commit()
    conn.close()


def get_user_permitted_site_names(user_id):
    conn = get_db()
    rows = conn.execute(
        """
        SELECT s.site_name FROM sites s
        JOIN user_site_permissions p ON p.site_id = s.id
        WHERE p.user_id = ? AND s.ativo = 1
        ORDER BY s.site_name
        """,
        (user_id,),
    ).fetchall()
    conn.close()
    # Fazenda adicional do cliente sem pagamento depois dos 7 dias some das telas dele.
    bloqueadas = sites_bloqueados_de_clientes(user_id)
    return _so_existentes([r["site_name"] for r in rows if r["site_name"] not in bloqueadas])


def get_user_permitted_site_ids(user_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT site_id FROM user_site_permissions WHERE user_id = ?", (user_id,)
    ).fetchall()
    conn.close()
    return {r["site_id"] for r in rows}


def set_user_permissions(user_id, site_ids):
    """Substitui as permissoes do usuario pelo conjunto de site_ids informado."""
    conn = get_db()
    conn.execute("DELETE FROM user_site_permissions WHERE user_id = ?", (user_id,))
    for site_id in site_ids:
        conn.execute(
            "INSERT INTO user_site_permissions (user_id, site_id) VALUES (?, ?)",
            (user_id, site_id),
        )
    conn.commit()
    conn.close()


def get_user_report_site_ids(user_id):
    """Fazendas marcadas na coluna 'Receber relatorios' -- independente do
    acesso normal a fazenda (`user_site_permissions`); e' uma escolha a
    parte, feita fazenda por fazenda, de quem deve receber o relatorio de
    WhatsApp daquela fazenda."""
    conn = get_db()
    rows = conn.execute(
        "SELECT site_id FROM user_report_permissions WHERE user_id = ?", (user_id,)
    ).fetchall()
    conn.close()
    return {r["site_id"] for r in rows}


def set_user_report_permissions(user_id, site_ids):
    """Substitui as fazendas marcadas pra esse usuario receber relatorio."""
    conn = get_db()
    conn.execute("DELETE FROM user_report_permissions WHERE user_id = ?", (user_id,))
    for site_id in site_ids:
        conn.execute(
            "INSERT INTO user_report_permissions (user_id, site_id) VALUES (?, ?)",
            (user_id, site_id),
        )
    conn.commit()
    conn.close()


def set_site_whatsapp_user_recipients(site_name, user_ids):
    """Substitui os USUARIOS marcados pra receber relatorio DESSA fazenda
    -- mesmo padrao de `set_user_report_permissions` (substitui, nao
    empilha), so' que fixando o site e variando os usuarios (direcao
    inversa: usada pela tela "WhatsApp" que edita por fazenda, nao por
    pessoa). So' mexe em `user_report_permissions` -- NUNCA em
    `subordinado_report_permissions` (subordinado continua sendo
    editado so' na tela do dono dele, `admin_user_subordinados`, onde a
    elegibilidade dele -- so' fazenda que o dono ja recebe -- e' de
    fato aplicada; duplicar essa regra aqui arriscaria as duas telas
    divergirem)."""
    conn = get_db()
    site_row = conn.execute("SELECT id FROM sites WHERE site_name = ?", (site_name,)).fetchone()
    if not site_row:
        conn.close()
        return
    site_id = site_row["id"]
    conn.execute("DELETE FROM user_report_permissions WHERE site_id = ?", (site_id,))
    for user_id in user_ids:
        conn.execute(
            "INSERT INTO user_report_permissions (user_id, site_id) VALUES (?, ?)",
            (user_id, site_id),
        )
    conn.commit()
    conn.close()


def get_owner_subordinados(owner_user_id):
    """Lista de subordinados de um usuario (aba Usuarios > Subordinados) --
    cada um e' so um contato leve (nome + telefone), sem login/senha, que
    recebe relatorio de WhatsApp de um subconjunto das fazendas que o
    proprio "dono" (owner_user_id) ja recebe -- pensado pra dividir uma
    equipe de campo entre varias fazendas do mesmo proprietario. Cada
    dict tem {id, nome, telefone, site_ids, whatsapp_pausado}."""
    conn = get_db()
    subs = conn.execute(
        "SELECT id, nome, telefone, whatsapp_pausado, pelo_cliente FROM subordinados WHERE owner_user_id = ? ORDER BY nome", (owner_user_id,)
    ).fetchall()
    resultado = []
    for s in subs:
        site_ids = {
            r["site_id"] for r in conn.execute(
                "SELECT site_id FROM subordinado_report_permissions WHERE subordinado_id = ?", (s["id"],)
            )
        }
        resultado.append({
            "id": s["id"], "nome": s["nome"], "telefone": s["telefone"], "site_ids": site_ids,
            "whatsapp_pausado": bool(s["whatsapp_pausado"]), "pelo_cliente": bool(s["pelo_cliente"]),
        })
    conn.close()
    return resultado


def create_subordinado(owner_user_id, nome, telefone, pelo_cliente=False):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO subordinados (owner_user_id, nome, telefone, pelo_cliente) VALUES (?, ?, ?, ?)",
        (owner_user_id, nome, telefone, 1 if pelo_cliente else 0),
    )
    conn.commit()
    novo_id = cur.lastrowid
    conn.close()
    return novo_id


def update_subordinado(subordinado_id, nome, telefone):
    conn = get_db()
    conn.execute(
        "UPDATE subordinados SET nome = ?, telefone = ? WHERE id = ?", (nome, telefone, subordinado_id)
    )
    conn.commit()
    conn.close()


def delete_subordinado(subordinado_id):
    conn = get_db()
    conn.execute("DELETE FROM subordinados WHERE id = ?", (subordinado_id,))
    conn.commit()
    conn.close()


def set_subordinado_whatsapp_pausado(subordinado_id, pausado):
    """Mesmo padrao de `set_user_whatsapp_pausado`, pra' subordinado --
    pausa em todas as fazendas dele de uma vez, sem apagar
    `subordinado_report_permissions`."""
    conn = get_db()
    conn.execute(
        "UPDATE subordinados SET whatsapp_pausado = ? WHERE id = ?", (1 if pausado else 0, subordinado_id)
    )
    conn.commit()
    conn.close()


def set_subordinado_report_sites(subordinado_id, site_ids):
    """Substitui as fazendas marcadas pra esse subordinado receber
    relatorio -- mesmo padrao de `set_user_report_permissions`, so' que
    pra tabela de subordinados."""
    conn = get_db()
    conn.execute("DELETE FROM subordinado_report_permissions WHERE subordinado_id = ?", (subordinado_id,))
    for site_id in site_ids:
        conn.execute(
            "INSERT INTO subordinado_report_permissions (subordinado_id, site_id) VALUES (?, ?)",
            (subordinado_id, site_id),
        )
    conn.commit()
    conn.close()


# --- Assinaturas do app (clientes pagantes) ---------------------------------

RECURSOS_PLANO = [
    ("clima", "Clima agora e previsão de 5 dias"),
    # Abas do site liberadas pro cliente do plano (pedido do Alan, 31/10/2026)
    # -- ele so' ve as fazendas liberadas pra ele (estimadas, ver
    # "fazenda_estimada", ou a real da estacao dele no Premium + Estacao).
    ("site_mapa", "Site: Mapa"),
    ("site_alertas", "Site: Alertas"),
    ("site_graficos", "Site: Gráficos"),
    ("site_manejos", "Site: Manejos"),
    ("site_recomendacoes", "Site: Recomendações"),
    ("fazenda_estimada", "Cada lavoura vira uma fazenda estimada no site (como no Mapas de Estudo)"),
    ("esporos", "Esporos estimados na região (por doença)"),
    ("risco", "Risco de infecção pelo clima (agora e próximos 5 dias)"),
    ("fungicidas", "Recomendação de fungicidas químicos e biológicos"),
    ("regiao", "Mapa da região com as estações próximas (sem identificar as fazendas)"),
    # Relatorio da fazenda por WhatsApp (pedido do Alan, 08/11/2026): Free so' texto;
    # Premium e Premium + Estacao tambem o PDF.
    ("whatsapp_texto", "Relatório por WhatsApp (texto)"),
    ("whatsapp_pdf", "Relatório em PDF por WhatsApp"),
    # Aba Graficos do app (pedido do Alan, 08/11/2026): sem ele, so' a tabela de
    # favorabilidade; com ele, tambem os graficos de 7 dias + 5 de previsao.
    ("graficos_app", "Gráficos: 7 dias de histórico e 5 de previsão"),
    # Numero de esporos nas caixas (pedido do Alan, 08/11/2026): sem ele o
    # cliente ve so' Alto/Medio/Baixo; padrao so' no Premium + Estacao.
    ("esporos_numero", "Número de esporos (sem ele: Alto, Médio e Baixo)"),
    # Copia diaria no Google Drive no lugar do WhatsApp (pedido do Alan, 26/11/2026): o plano da fazenda
    # decide quais arquivos dela vao pro Drive.
    ("drive_pdf", "Google Drive: relatório em PDF"),
    ("drive_txt", "Google Drive: relatório em texto (TXT)"),
    ("drive_ndvi", "Google Drive: imagem NDVI nova"),
]
RECURSOS_DRIVE = ("drive_pdf", "drive_txt", "drive_ndvi")
# O que o cliente ve na lista do plano (cadastro, /planos, Minha assinatura): sem WhatsApp (saiu em 26/11/2026)
# nem Google Drive (copia interna da OneAgro).
RECURSOS_PLANO_CLIENTE = [(c, r) for c, r in RECURSOS_PLANO if not c.startswith(("whatsapp_", "drive_"))]
_ABAS_SITE = ["site_mapa", "site_alertas", "site_graficos", "site_manejos", "site_recomendacoes"]
PLANOS_PADRAO = [  # (nome, recursos, lavouras, a venda ja' de inicio)
    ("Essencial", ["clima", "whatsapp_texto", "drive_pdf", "drive_txt", "drive_ndvi"], 1, True),
    ("Básico", ["clima", "site_mapa", "site_alertas", "fazenda_estimada", "esporos", "whatsapp_texto", "drive_pdf", "drive_txt", "drive_ndvi"], 3, False),
    ("Avançado", ["clima"] + _ABAS_SITE + ["fazenda_estimada", "esporos", "risco", "fungicidas", "regiao",
                                          "whatsapp_texto", "whatsapp_pdf", "graficos_app", "drive_pdf", "drive_txt", "drive_ndvi"], 10, False),
    # Fazenda real (estacao BioScout do cliente), liberada pelo Master -- sem fazenda estimada.
    ("Inteligência", ["clima"] + _ABAS_SITE + ["esporos", "risco", "fungicidas", "regiao",
                                                    "whatsapp_texto", "whatsapp_pdf", "graficos_app", "esporos_numero", "drive_pdf", "drive_txt", "drive_ndvi"], 10, False),
]
# Nomes antigos -> novos (pedido do Alan, 09/11/2026).
PLANOS_RENOMEADOS = [("Free", "Essencial"), ("Premium", "Avançado"), ("Premium + Estação", "Inteligência")]
# Plano das fazendas REAIS (estacao BioScout) -- pedido do Alan, 09/11/2026.
PLANO_FAZENDA_REAL = "Inteligência"
# Plano de valor zero (Free) nao tem cobranca: a assinatura fica liberada
# "sem prazo" (cortesia_ate nessa data) ate' o cliente trocar de plano.
SEM_PRAZO = "2999-12-31"
CICLOS_PLANO = {"MONTHLY": ("Mensal", 1), "QUARTERLY": ("Trimestral", 3), "SEMIANNUALLY": ("Semestral", 6), "YEARLY": ("Anual", 12)}
# Plano pago vale 1 ano a partir do pagamento (pedido do Alan, 08/11/2026).
MESES_VALIDADE_PAGO = 12
PAGAMENTO_CONFIRMADO = ("CONFIRMED", "RECEIVED", "RECEIVED_IN_CASH")


# Moeda do valor do plano (pedido do Alan, 07/11/2026). Plano em dolar e'
# cobrado em reais no Asaas, convertido pela cotacao do dia (`cotacao.py`).
MOEDAS = {"BRL": "R$", "USD": "U$"}


def _plano_row_to_dict(r):
    d = dict(r)
    d["moeda"] = d.get("moeda") if d.get("moeda") in MOEDAS else "BRL"
    d["simbolo"] = MOEDAS[d["moeda"]]
    try:
        d["recursos"] = [c for c in json.loads(d["recursos"] or "[]") if c in dict(RECURSOS_PLANO)]
    except ValueError:
        d["recursos"] = []
    d["ciclo_label"], meses = CICLOS_PLANO.get(d["ciclo"], (d["ciclo"], 12))
    # Valor do plano = total de 12 meses, dividido em parcelas pelo ciclo
    # (pedido do Alan, 08/11/2026): Mensal 12x, Trimestral 4x, Semestral 2x, Anual 1x.
    d["parcelas"] = max(1, 12 // meses)
    d["preco_por_area"] = bool(d.get("preco_por_area"))
    d["valor_parcela"] = round(float(d["valor"] or 0) / d["parcelas"], 2)
    return d


def get_planos(apenas_ativos=False):
    conn = get_db()
    sql = "SELECT * FROM planos" + (" WHERE ativo = 1" if apenas_ativos else "") + " ORDER BY ordem, valor, id"
    rows = conn.execute(sql).fetchall()
    conn.close()
    return [_plano_row_to_dict(r) for r in rows]


def get_plano(plano_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM planos WHERE id = ?", (plano_id,)).fetchone()
    conn.close()
    return _plano_row_to_dict(row) if row else None


def salvar_plano(plano_id, nome, descricao, valor, ciclo, max_pontos, raio_km, recursos, ativo, ordem, moeda="BRL",
                 preco_por_area=False):
    """Cria (plano_id None) ou atualiza um plano. Mudar o valor aqui NAO
    muda a cobranca de quem ja assinou (fica a do Asaas) -- so' vale pra
    assinatura nova."""
    if ciclo not in CICLOS_PLANO:
        raise ValueError("ciclo invalido")
    if moeda not in MOEDAS:
        raise ValueError("moeda invalida")
    valores = (
        nome, descricao, float(valor), ciclo, int(max_pontos), float(raio_km),
        json.dumps([c for c in recursos if c in dict(RECURSOS_PLANO)]), 1 if ativo else 0, int(ordem), moeda,
        1 if preco_por_area else 0,
    )
    conn = get_db()
    if plano_id:
        conn.execute(
            "UPDATE planos SET nome=?, descricao=?, valor=?, ciclo=?, max_pontos=?, raio_km=?, recursos=?, ativo=?, ordem=?,"
            " moeda=?, preco_por_area=? WHERE id = ?", valores + (plano_id,),
        )
    else:
        cur = conn.execute(
            "INSERT INTO planos (nome, descricao, valor, ciclo, max_pontos, raio_km, recursos, ativo, ordem, moeda,"
            " preco_por_area) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", valores,
        )
        plano_id = cur.lastrowid
    conn.commit()
    conn.close()
    return plano_id


def plano_em_uso(plano_id):
    conn = get_db()
    row = conn.execute("SELECT 1 FROM assinaturas WHERE plano_id = ? LIMIT 1", (plano_id,)).fetchone()
    conn.close()
    return row is not None


def excluir_plano(plano_id):
    """So' plano sem nenhuma assinatura -- os outros se desativam (somem
    da pagina de planos, quem ja assinou continua)."""
    if plano_em_uso(plano_id):
        return False
    conn = get_db()
    conn.execute("DELETE FROM planos WHERE id = ?", (plano_id,))
    conn.commit()
    conn.close()
    return True


def criar_cliente(username, password, email, telefone, cpf_cnpj, plano_id, password_hash=None):
    """Usuario do app (`is_cliente=1`, nunca admin) + assinatura pendente.
    Devolve o id do usuario."""
    agora = _agora_cuiaba()
    conn = get_db()
    try:
        # Fazenda do cliente nao vem da BioScout: ele ve os dados a partir do dia do cadastro (pedido do Alan,
        # 23/11/2026); o Master muda em Gerenciar Clientes / Usuarios.
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, is_admin, is_master, is_cliente, email, telefone, dados_desde)"
            " VALUES (?, ?, 0, 0, 1, ?, ?, ?)",
            (username, password_hash or generate_password_hash(password), email, telefone, agora[:10]),
        )
        user_id = cur.lastrowid
        conn.execute(
            "INSERT INTO assinaturas (user_id, plano_id, status, cpf_cnpj, criado_em, atualizado_em)"
            " VALUES (?, ?, 'pendente', ?, ?, ?)",
            (user_id, plano_id, cpf_cnpj, agora, agora),
        )
        conn.commit()
    finally:
        conn.close()
    return user_id


_CAMPOS_SOLICITACAO = (
    "username", "nome_completo", "perfil", "email", "telefone", "tipo", "empresa",
    "cidade", "uf", "culturas", "area_ha", "mensagem", "user_id", "grupo_cultura", "area_preco_ha", "grupo_economico",
)


def _tabela_pedidos_contato(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS pedidos_contato (id INTEGER PRIMARY KEY AUTOINCREMENT, perfil TEXT, nome TEXT, "
        "empresa TEXT, telefone TEXT, email TEXT, criado_em TEXT)")
    # 1a etapa do cadastro do produtor (pedido do Alan, 13/11/2026): grupo, fazendas e se virou conta.
    for coluna in ("grupo_economico TEXT", "fazendas TEXT", "concluido INTEGER DEFAULT 0", "atualizado_em TEXT"):
        try:
            conn.execute(f"ALTER TABLE pedidos_contato ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass


def registrar_pedido_contato(perfil, nome, empresa, telefone, email):
    """Tecnico do setor / quem quer representar a OneAgro (pedido do Alan, 13/11/2026): nao cria conta,
    so' guarda o pedido pra OneAgro entrar em contato (Gerenciar Clientes > Pedidos de contato)."""
    conn = get_db()
    _tabela_pedidos_contato(conn)
    conn.execute("INSERT INTO pedidos_contato (perfil, nome, empresa, telefone, email, criado_em) VALUES (?, ?, ?, ?, ?, ?)",
                 (perfil, nome, empresa, telefone, email, _agora_cuiaba()))
    conn.commit()
    conn.close()


def salvar_pre_cadastro(nome, telefone, email, grupo_economico, fazendas):
    """Produtor que passou da 1a etapa do cadastro (pedido do Alan, 13/11/2026): os dados ficam gravados
    mesmo se nao terminar. Mesmo celular ou e-mail ainda nao concluido = atualiza a mesma linha."""
    conn = get_db()
    _tabela_pedidos_contato(conn)
    agora = _agora_cuiaba()
    row = conn.execute(
        "SELECT id FROM pedidos_contato WHERE perfil = 'produtor' AND COALESCE(concluido, 0) = 0 "
        "AND ((telefone = ? AND ? != '') OR (lower(email) = lower(?) AND ? != '')) ORDER BY id DESC LIMIT 1",
        (telefone, telefone, email, email)).fetchone()
    if row:
        conn.execute("UPDATE pedidos_contato SET nome = ?, telefone = ?, email = ?, grupo_economico = ?, fazendas = ?, "
                     "atualizado_em = ? WHERE id = ?", (nome, telefone, email, grupo_economico, fazendas, agora, row["id"]))
        pedido_id = row["id"]
    else:
        cur = conn.execute(
            "INSERT INTO pedidos_contato (perfil, nome, empresa, telefone, email, criado_em, grupo_economico, fazendas, "
            "concluido, atualizado_em) VALUES ('produtor', ?, '', ?, ?, ?, ?, ?, 0, ?)",
            (nome, telefone, email, agora, grupo_economico, fazendas, agora))
        pedido_id = cur.lastrowid
    conn.commit()
    conn.close()
    return pedido_id


def concluir_pre_cadastro(telefone, email):
    """A conta foi criada: o pre-cadastro sai de Gerenciar Clientes (fica no Excel como "Conta criada")."""
    conn = get_db()
    _tabela_pedidos_contato(conn)
    conn.execute("UPDATE pedidos_contato SET concluido = 1, atualizado_em = ? WHERE perfil = 'produtor' "
                 "AND COALESCE(concluido, 0) = 0 AND ((telefone = ? AND ? != '') OR (lower(email) = lower(?) AND ? != ''))",
                 (_agora_cuiaba(), telefone, telefone, email, email))
    conn.commit()
    conn.close()


def pedidos_contato(incluir_concluidos=False):
    conn = get_db()
    try:
        _tabela_pedidos_contato(conn)
        rows = conn.execute("SELECT * FROM pedidos_contato" + ("" if incluir_concluidos else " WHERE COALESCE(concluido, 0) = 0")
                            + " ORDER BY id DESC").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return [dict(r) for r in rows]


def apagar_pedido_contato(pedido_id):
    conn = get_db()
    try:
        conn.execute("DELETE FROM pedidos_contato WHERE id = ?", (pedido_id,))
        conn.commit()
    except sqlite3.OperationalError:
        pass
    conn.close()


def registrar_cadastro(dados):
    """Registro de uma conta criada em /solicitar-acesso, pra tela "Novos
    cadastros" do Master (nao e' a conta em si -- essa fica em users)."""
    conn = get_db()
    try:
        cur = conn.execute(
            f"INSERT INTO solicitacoes_acesso ({', '.join(_CAMPOS_SOLICITACAO)}, password_hash, status, criado_em)"
            f" VALUES ({', '.join('?' for _ in _CAMPOS_SOLICITACAO)}, '', 'cadastrado', ?)",
            tuple(dados.get(c) for c in _CAMPOS_SOLICITACAO) + (_agora_cuiaba(),),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _apagar_cadastros_sem_conta(conn):
    """Cadastro cuja conta foi excluida some de Novos cadastros (pedido do
    Alan, 01/11/2026) -- inclusive os que ficaram de antes da regra."""
    conn.execute(
        "DELETE FROM solicitacoes_acesso WHERE status = 'cadastrado'"
        " AND (user_id IS NULL OR user_id NOT IN (SELECT id FROM users))"
    )
    conn.commit()


def get_cadastro_do_usuario(user_id):
    """Registro do cadastro (mais recente) da conta, ou None."""
    conn = get_db()
    row = conn.execute("SELECT * FROM solicitacoes_acesso WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_cadastros(limite=200):
    """Mais recentes primeiro (so' os com conta ainda existente)."""
    conn = get_db()
    _apagar_cadastros_sem_conta(conn)
    rows = conn.execute(
        "SELECT s.*, u.id IS NOT NULL AS conta_existe FROM solicitacoes_acesso s"
        " LEFT JOIN users u ON u.id = s.user_id WHERE s.status = 'cadastrado' ORDER BY s.id DESC LIMIT ?",
        (limite,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def existe_master():
    conn = get_db()
    row = conn.execute("SELECT 1 FROM users WHERE is_master = 1 LIMIT 1").fetchone()
    conn.close()
    return row is not None


def contar_cadastros_nao_vistos():
    conn = get_db()
    _apagar_cadastros_sem_conta(conn)
    n = conn.execute("SELECT COUNT(*) FROM solicitacoes_acesso WHERE status = 'cadastrado' AND visto = 0").fetchone()[0]
    conn.close()
    return n


def marcar_cadastros_vistos():
    conn = get_db()
    conn.execute("UPDATE solicitacoes_acesso SET visto = 1 WHERE status = 'cadastrado' AND visto = 0")
    conn.commit()
    conn.close()


def usuarios_por_email(email):
    """Contas com esse e-mail (sem diferenciar maiusculas) -- "Entrar com Google" (pedido do Alan, 26/11/2026)."""
    email = (email or "").strip().lower()
    if not email:
        return []
    conn = get_db()
    rows = conn.execute("SELECT * FROM users WHERE lower(trim(email)) = ?", (email,)).fetchall()
    conn.close()
    return rows


def conta_com_contato(telefone, email="", exceto_user_id=None):
    """Ja' existe conta com esse celular (mesmos digitos, ou os mesmos 11
    ultimos -- com ou sem o 55 na frente) ou e-mail? Usado pra barrar o
    segundo cadastro da mesma pessoa (pedido do Alan, 01/11/2026).
    Devolve "telefone", "email" ou None."""
    digitos = "".join(ch for ch in (telefone or "") if ch.isdigit())
    email = (email or "").strip().lower()
    conn = get_db()
    rows = conn.execute("SELECT id, telefone, email FROM users").fetchall()
    conn.close()
    for r in rows:
        if exceto_user_id and r["id"] == exceto_user_id:
            continue
        outro = "".join(ch for ch in (r["telefone"] or "") if ch.isdigit())
        if digitos and outro and len(digitos) >= 10 and (outro == digitos or outro[-11:] == digitos[-11:]):
            return "telefone"
        if email and (r["email"] or "").strip().lower() == email:
            return "email"
    return None


def usuario_sem_maiusculas(username):
    """A conta com esse usuario, sem diferenciar maiusculas ("Esqueci minha senha", 26/11/2026)."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM users WHERE lower(username) = lower(?)", (username.strip(),)).fetchall()
    conn.close()
    return rows[0] if len(rows) == 1 else None


def username_em_uso(username):
    conn = get_db()
    row = conn.execute("SELECT 1 FROM users WHERE lower(username) = lower(?)", (username.strip(),)).fetchone()
    conn.close()
    return row is not None


def get_master_telefones():
    conn = get_db()
    rows = conn.execute("SELECT telefone FROM users WHERE is_master = 1 AND telefone != ''").fetchall()
    conn.close()
    return [r["telefone"] for r in rows if r["telefone"]]


def get_assinatura(user_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM assinaturas WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_assinatura_por_subscription(asaas_subscription_id):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM assinaturas WHERE asaas_subscription_id = ?", (asaas_subscription_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def atualizar_assinatura(user_id, **campos):
    permitidos = {"plano_id", "status", "cpf_cnpj", "asaas_customer_id", "asaas_subscription_id", "cortesia_ate",
                  "forma_pagamento"}
    campos = {k: v for k, v in campos.items() if k in permitidos}
    if not campos:
        return
    sets = ", ".join(f"{k} = ?" for k in campos)
    conn = get_db()
    conn.execute(
        f"UPDATE assinaturas SET {sets}, atualizado_em = ? WHERE user_id = ?",
        tuple(campos.values()) + (_agora_cuiaba(), user_id),
    )
    conn.commit()
    conn.close()


def _hoje_cuiaba():
    return _agora_cuiaba()[:10]


def acesso_ate(assinatura):
    """Ultimo dia (ISO) com acesso liberado: o maior entre o periodo pago
    e a cortesia do Master. None = nunca pagou nem ganhou cortesia."""
    if not assinatura:
        return None
    datas = [d for d in (assinatura.get("pago_ate"), assinatura.get("cortesia_ate")) if d]
    return max(datas) if datas else None


# Plano Free vale 7 dias a partir da abertura do cadastro (pedido do Alan,
# 08/11/2026); quem escolheu plano pago usa o Free nesse periodo ate' o
# pagamento ser aprovado.
DIAS_FREE = 7


def fim_free(assinatura):
    """Ultimo dia (ISO) do periodo Free: criacao da conta + DIAS_FREE."""
    criado = ((assinatura or {}).get("criado_em") or _hoje_cuiaba())[:10]
    return (datetime.strptime(criado, "%Y-%m-%d").date() + timedelta(days=DIAS_FREE)).isoformat()


def plano_free():
    """O plano gratis (pelo nome "Essencial", ex-"Free"; senao o 1o de valor 0 sem preco pela area, a venda antes)."""
    planos = get_planos()
    return (next((p for p in planos if p["nome"].strip().lower() in ("essencial", "free")), None)
            or next((p for p in planos if p["valor"] <= 0 and not p.get("preco_por_area") and p["ativo"]), None)
            or next((p for p in planos if p["valor"] <= 0 and not p.get("preco_por_area")), None))


def assinatura_liberada(assinatura):
    fim = acesso_ate(assinatura)
    return bool(fim) and fim >= _hoje_cuiaba()


def _somar_meses(data_iso, meses):
    d = datetime.strptime(data_iso, "%Y-%m-%d").date()
    mes = d.month - 1 + meses
    ano, mes = d.year + mes // 12, mes % 12 + 1
    dias_no_mes = [31, 29 if ano % 4 == 0 and (ano % 100 != 0 or ano % 400 == 0) else 28,
                   31, 30, 31, 30, 31, 31, 30, 31, 30, 31][mes - 1]
    return d.replace(year=ano, month=mes, day=min(d.day, dias_no_mes))


def credito_para_upgrade(user_id, subscription_id):
    """R$ ja' pago na assinatura atual e ainda dentro da validade (1 ano do
    pagamento) -- vira desconto no upgrade. Pagamentos de antes da coluna
    `subscription_id` (NULL) contam como da assinatura atual."""
    hoje = _hoje_cuiaba()
    marcadores = ",".join("?" * len(PAGAMENTO_CONFIRMADO))
    conn = get_db()
    rows = conn.execute(
        f"SELECT valor, vencimento FROM assinatura_pagamentos WHERE user_id = ? AND status IN ({marcadores})"
        " AND vencimento IS NOT NULL AND ponto_id IS NULL AND (subscription_id IS NULL OR subscription_id = ?)",
        (user_id,) + PAGAMENTO_CONFIRMADO + (subscription_id or "",),
    ).fetchall()
    conn.close()
    return round(sum(r["valor"] or 0 for r in rows
                     if _somar_meses(r["vencimento"], MESES_VALIDADE_PAGO).isoformat() >= hoje), 2)


def fechar_pagamentos_sem_assinatura(user_id, subscription_id):
    """Depois do upgrade: pagamentos sem assinatura anotada passam a ser da
    antiga, pra o credito nao ser usado de novo num proximo upgrade."""
    conn = get_db()
    conn.execute("UPDATE assinatura_pagamentos SET subscription_id = ? WHERE user_id = ? AND subscription_id IS NULL"
                 " AND ponto_id IS NULL",
                 (subscription_id or "(antiga)", user_id))
    conn.commit()
    conn.close()


def registrar_pagamento(user_id, asaas_payment_id, valor, status, vencimento, invoice_url, subscription_id=None,
                        ponto_id=None):
    """Grava/atualiza um pagamento (webhook do Asaas, que pode chegar
    repetido -- idempotente) e recalcula ate' quando o cliente tem
    acesso: cada pagamento confirmado vale 1 ano a partir do vencimento
    (`MESES_VALIDADE_PAGO`). Estorno/exclusao tira o periodo. Com
    `ponto_id` (cobranca de fazenda adicional) so' mexe na validade daquela
    fazenda (`adicional_pago_ate`), nunca na assinatura do plano."""
    conn = get_db()
    conn.execute(
        "INSERT INTO assinatura_pagamentos (asaas_payment_id, user_id, valor, status, vencimento, invoice_url, atualizado_em,"
        " subscription_id, ponto_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(asaas_payment_id) DO UPDATE SET valor=excluded.valor, status=excluded.status,"
        " vencimento=excluded.vencimento, invoice_url=COALESCE(excluded.invoice_url, invoice_url),"
        " atualizado_em=excluded.atualizado_em, subscription_id=COALESCE(excluded.subscription_id, subscription_id),"
        " ponto_id=COALESCE(excluded.ponto_id, ponto_id)",
        (asaas_payment_id, user_id, valor, status, vencimento, invoice_url, _agora_cuiaba(), subscription_id, ponto_id),
    )
    marcadores = ",".join("?" * len(PAGAMENTO_CONFIRMADO))
    if ponto_id:
        pago_ate = None
        for r in conn.execute(
            f"SELECT vencimento FROM assinatura_pagamentos WHERE ponto_id = ? AND status IN ({marcadores})"
            " AND vencimento IS NOT NULL", (ponto_id,) + PAGAMENTO_CONFIRMADO,
        ):
            fim = _somar_meses(r["vencimento"], MESES_VALIDADE_PAGO).isoformat()
            pago_ate = max(pago_ate or fim, fim)
        conn.execute("UPDATE cliente_pontos SET adicional_pago_ate = ?,"
                     " adicional_status = CASE WHEN ? IS NOT NULL AND adicional_status = 'pendente' THEN 'ativa'"
                     " ELSE adicional_status END WHERE id = ?", (pago_ate, pago_ate, ponto_id))
        conn.commit()
        conn.close()
        return
    assinatura = conn.execute("SELECT status FROM assinaturas WHERE user_id = ?", (user_id,)).fetchone()
    pago_ate = None
    for r in conn.execute(
        f"SELECT vencimento FROM assinatura_pagamentos WHERE user_id = ? AND status IN ({marcadores}) AND vencimento IS NOT NULL"
        " AND ponto_id IS NULL",
        (user_id,) + PAGAMENTO_CONFIRMADO,
    ):
        fim = _somar_meses(r["vencimento"], MESES_VALIDADE_PAGO).isoformat()
        pago_ate = max(pago_ate or fim, fim)
    novo_status = assinatura["status"] if assinatura else "pendente"
    if status in PAGAMENTO_CONFIRMADO and novo_status != "cancelada":
        novo_status = "ativa"
    elif status == "OVERDUE" and novo_status != "cancelada":
        novo_status = "atrasada"
    conn.execute(
        "UPDATE assinaturas SET pago_ate = ?, status = ?, atualizado_em = ? WHERE user_id = ?",
        (pago_ate, novo_status, _agora_cuiaba(), user_id),
    )
    conn.commit()
    conn.close()


def get_pagamentos(user_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM assinatura_pagamentos WHERE user_id = ? ORDER BY vencimento DESC", (user_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_clientes():
    conn = get_db()
    rows = conn.execute(
        "SELECT u.id, u.username, u.email, u.telefone, a.plano_id, a.status, a.pago_ate, a.cortesia_ate, a.criado_em,"
        " p.nome AS plano_nome, (SELECT COUNT(*) FROM cliente_pontos cp WHERE cp.user_id = u.id) AS n_pontos"
        " FROM users u LEFT JOIN assinaturas a ON a.user_id = u.id LEFT JOIN planos p ON p.id = a.plano_id"
        " WHERE u.is_cliente = 1 ORDER BY u.username COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fazendas_estimadas_de_clientes():
    """Fazendas estimadas do app (nao as ligadas): [{site_name, uf, user_id, raio_km}] -- usado pra
    aplicar o raio por estado (pedido do Alan, 13/11/2026)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT p.site_name, p.uf, p.user_id, v.raio_km FROM cliente_pontos p JOIN virtual_farms v ON v.site_name = p.site_name"
        " WHERE p.site_name IS NOT NULL AND COALESCE(p.vinculada, 0) = 0"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_virtual_farm_raio(site_name, raio_km):
    conn = get_db()
    conn.execute("UPDATE virtual_farms SET raio_km = ? WHERE site_name = ?", (raio_km, site_name))
    conn.commit()
    conn.close()


def uf_do_cliente_ponto(ponto_id):
    conn = get_db()
    row = conn.execute("SELECT uf FROM cliente_pontos WHERE id = ?", (ponto_id,)).fetchone()
    conn.close()
    return (row["uf"] or "").strip().upper() if row else ""


def get_cliente_pontos(user_id):
    conn = get_db()
    rows = conn.execute("SELECT * FROM cliente_pontos WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_cliente_ponto(user_id, ponto_id):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM cliente_pontos WHERE id = ? AND user_id = ?", (ponto_id, user_id)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# Situacao da cobranca de cada fazenda do cliente (`cliente_pontos.adicional_status`):
# NULL = coberta pelo plano; "incluida" = area a mais sem custo extra; "pendente" =
# cobranca gerada, aguardando pagamento; "ativa" = paga; "sob_consulta" = faixa sem
# preco na tabela de apoio; "cancelada" = cobranca cancelada.
ADICIONAL_COBERTA = (None, "", "incluida")


def fim_free_ponto(ponto):
    """Ultimo dia (ISO) dos 7 dias de acesso gratis da fazenda adicional."""
    criado = (ponto.get("criado_em") or _hoje_cuiaba())[:10]
    return (datetime.strptime(criado, "%Y-%m-%d").date() + timedelta(days=DIAS_FREE)).isoformat()


def ponto_liberado(ponto):
    """Fazenda do cliente com acesso: coberta pelo plano, paga, ou nos 7
    dias gratis depois de criada (pedido do Alan, 08/11/2026)."""
    if ponto.get("adicional_status") in ADICIONAL_COBERTA:
        return True
    hoje = _hoje_cuiaba()
    return (ponto.get("adicional_pago_ate") or "") >= hoje or fim_free_ponto(ponto) >= hoje


def sites_bloqueados_de_clientes(user_id=None):
    """site_name das fazendas adicionais sem pagamento depois dos 7 dias."""
    conn = get_db()
    sql = ("SELECT * FROM cliente_pontos WHERE site_name IS NOT NULL AND adicional_status IS NOT NULL"
           " AND adicional_status NOT IN ('', 'incluida')")
    rows = conn.execute(sql + (" AND user_id = ?" if user_id else ""), (user_id,) if user_id else ()).fetchall()
    conn.close()
    return {r["site_name"] for r in rows if not ponto_liberado(dict(r))}


def set_adicional_ponto(ponto_id, **campos):
    permitidos = {"area_preco_ha", "adicional_status", "adicional_subscription_id", "adicional_total", "adicional_moeda"}
    campos = {k: v for k, v in campos.items() if k in permitidos}
    if not campos:
        return
    conn = get_db()
    conn.execute(f"UPDATE cliente_pontos SET {', '.join(f'{k} = ?' for k in campos)} WHERE id = ?",
                 tuple(campos.values()) + (ponto_id,))
    conn.commit()
    conn.close()


def get_ponto_por_subscription(subscription_id):
    if not subscription_id:
        return None
    conn = get_db()
    row = conn.execute("SELECT * FROM cliente_pontos WHERE adicional_subscription_id = ?", (subscription_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_ponto_por_id(ponto_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM cliente_pontos WHERE id = ?", (ponto_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def atualizar_dados_cadastro(user_id, **campos):
    """Cliente corrige os proprios dados na Conta do app (pedido do Alan, 08/11/2026)."""
    permitidos = {"nome_completo", "grupo_economico", "email", "telefone", "culturas", "area_ha", "area_preco_ha",
                  "grupo_cultura", "empresa", "cidade", "uf"}
    campos = {k: v for k, v in campos.items() if k in permitidos}
    conn = get_db()
    row = conn.execute("SELECT id FROM solicitacoes_acesso WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    if row and campos:
        conn.execute(f"UPDATE solicitacoes_acesso SET {', '.join(f'{k} = ?' for k in campos)} WHERE id = ?",
                     tuple(campos.values()) + (row["id"],))
        conn.commit()
    conn.close()


def editar_cliente_ponto(ponto_id, nome, lat, lon, culturas, area_ha, area_preco_ha, cidade, uf):
    conn = get_db()
    conn.execute("UPDATE cliente_pontos SET nome = ?, lat = ?, lon = ?, culturas = ?, area_ha = ?, area_preco_ha = ?,"
                 " cidade = ?, uf = ? WHERE id = ?", (nome, lat, lon, culturas, area_ha, area_preco_ha, cidade, uf, ponto_id))
    conn.commit()
    conn.close()


def somar_ao_cadastro(user_id, culturas, area_ha, area_preco_ha, grupo_cultura):
    """Fazenda nova do cliente entra no total do cadastro (culturas, area,
    area do preco e tipos) -- base do preco pela area dali pra frente."""
    conn = get_db()
    row = conn.execute("SELECT id FROM solicitacoes_acesso WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    if row:
        conn.execute("UPDATE solicitacoes_acesso SET culturas = ?, area_ha = ?, area_preco_ha = ?, grupo_cultura = ? WHERE id = ?",
                     (culturas, area_ha, area_preco_ha, grupo_cultura, row["id"]))
        conn.commit()
    conn.close()


def criar_cliente_ponto(user_id, nome, lat, lon, cultura=""):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO cliente_pontos (user_id, nome, lat, lon, cultura, criado_em) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, nome, lat, lon, cultura, _agora_cuiaba()),
    )
    conn.commit()
    conn.close()
    return cur.lastrowid


def set_culturas_do_ponto(ponto_id, culturas, area_ha, cidade=None, uf=None):
    """Culturas ("Soja (500 ha), Milho (300 ha)"), area, cidade e UF do local de plantio."""
    conn = get_db()
    conn.execute("UPDATE cliente_pontos SET culturas = ?, area_ha = ?, cidade = COALESCE(?, cidade), uf = COALESCE(?, uf)"
                 " WHERE id = ?", (culturas, area_ha, cidade, uf, ponto_id))
    conn.commit()
    conn.close()


def site_ids_por_nome(site_names):
    """{site_name: id} das fazendas pedidas (tabela `sites`)."""
    nomes = [s for s in site_names if s]
    if not nomes:
        return {}
    conn = get_db()
    rows = conn.execute(f"SELECT id, site_name FROM sites WHERE site_name IN ({','.join('?' * len(nomes))})", nomes).fetchall()
    conn.close()
    return {r["site_name"]: r["id"] for r in rows}


def ligar_ponto_a_fazenda(ponto_id, site_name):
    conn = get_db()
    conn.execute("UPDATE cliente_pontos SET site_name = ? WHERE id = ?", (site_name, ponto_id))
    conn.commit()
    conn.close()


def receber_relatorio_da_fazenda(user_id, site_name):
    """Marca o usuario pra receber os relatorios de WhatsApp dessa fazenda
    (sem tirar as outras marcacoes)."""
    conn = get_db()
    row = conn.execute("SELECT id FROM sites WHERE site_name = ?", (site_name,)).fetchone()
    if row:
        conn.execute("INSERT OR IGNORE INTO user_report_permissions (user_id, site_id) VALUES (?, ?)", (user_id, row["id"]))
        conn.commit()
    conn.close()


def liberar_fazenda_para_usuario(user_id, site_name):
    """Acrescenta UMA fazenda as permissoes do usuario (sem tirar as outras)."""
    conn = get_db()
    row = conn.execute("SELECT id FROM sites WHERE site_name = ?", (site_name,)).fetchone()
    if row:
        conn.execute(
            "INSERT OR IGNORE INTO user_site_permissions (user_id, site_id) VALUES (?, ?)", (user_id, row["id"]),
        )
        conn.commit()
    conn.close()


def desligar_fazenda_do_usuario(user_id, site_name):
    """Tira a fazenda das permissoes e do relatorio do usuario."""
    conn = get_db()
    row = conn.execute("SELECT id FROM sites WHERE site_name = ?", (site_name,)).fetchone()
    if row:
        conn.execute("DELETE FROM user_site_permissions WHERE user_id = ? AND site_id = ?", (user_id, row["id"]))
        conn.execute("DELETE FROM user_report_permissions WHERE user_id = ? AND site_id = ?", (user_id, row["id"]))
        conn.commit()
    conn.close()


def usuarios_ligados_a_fazenda(site_name):
    """Usuarios da equipe (nao clientes) com a fazenda liberada E recebendo o
    relatorio -- o "Ligar ao cliente" de um usuario (pedido do Alan, 10/11/2026)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT u.id, u.username, u.is_master, u.dados_desde FROM users u JOIN sites s ON s.site_name = ?"
        " JOIN user_site_permissions p ON p.user_id = u.id AND p.site_id = s.id"
        " JOIN user_report_permissions r ON r.user_id = u.id AND r.site_id = s.id"
        " WHERE u.is_cliente = 0 ORDER BY u.username COLLATE NOCASE", (site_name,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def excluir_cliente_ponto(user_id, ponto_id):
    """Apaga a lavoura e, se ela tinha virado fazenda estimada no site, a
    fazenda estimada junto. Devolve o site_name apagado (ou None)."""
    ponto = get_cliente_ponto(user_id, ponto_id)
    site_name = (ponto or {}).get("site_name")
    if site_name and get_virtual_farm(site_name) and not (ponto or {}).get("vinculada"):
        delete_virtual_farm(site_name)
    conn = get_db()
    conn.execute("DELETE FROM cliente_pontos WHERE id = ? AND user_id = ?", (ponto_id, user_id))
    conn.commit()
    conn.close()
    return site_name


# --- Plano de cada fazenda (pedido do Alan, 09/11/2026) ---------------------

_CAMPOS_PLANO_FAZENDA = ("plano_id", "validade", "cobrar", "pagador_nome", "cpf_cnpj", "email", "celular", "area_ha",
                         "asaas_customer_id", "asaas_subscription_id", "status", "pago_ate", "link_fatura",
                         "grupo_economico")


@_cache_requisicao
def get_planos_fazendas():
    """{site_name: linha de planos_fazenda} (fazendas do Mapas de Estudo)."""
    conn = get_db()
    linhas = {r["site_name"]: dict(r) for r in conn.execute("SELECT * FROM planos_fazenda").fetchall()}
    conn.close()
    return linhas


def salvar_plano_fazenda(site_name, **campos):
    campos = {k: v for k, v in campos.items() if k in _CAMPOS_PLANO_FAZENDA}
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO planos_fazenda (site_name) VALUES (?)", (site_name,))
    if campos:
        sets = ", ".join(f"{k} = ?" for k in campos)
        conn.execute(f"UPDATE planos_fazenda SET {sets}, atualizado_em = ? WHERE site_name = ?",
                     (*campos.values(), _agora_cuiaba(), site_name))
    conn.commit()
    conn.close()


def plano_fazenda_por_subscription(subscription_id):
    if not subscription_id:
        return None
    conn = get_db()
    row = conn.execute("SELECT * FROM planos_fazenda WHERE asaas_subscription_id = ?", (subscription_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def plano_fazenda_por_id(pf_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM planos_fazenda WHERE id = ?", (pf_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def registrar_pagamento_plano_fazenda(pf_id, status, vencimento_iso, link=None):
    """Pagamento confirmado = plano da fazenda vale 1 ano do vencimento
    (mesma regra do plano do cliente, MESES_VALIDADE_PAGO)."""
    pf = plano_fazenda_por_id(pf_id)
    if not pf:
        return
    campos = {"link_fatura": link or pf.get("link_fatura")}
    if status in PAGAMENTO_CONFIRMADO and vencimento_iso:
        fim = _somar_meses(vencimento_iso[:10], MESES_VALIDADE_PAGO).isoformat()
        if fim > (pf.get("pago_ate") or ""):
            campos.update(pago_ate=fim, status="ativa")
    salvar_plano_fazenda(pf["site_name"], **campos)


def grupos_economicos():
    """Nomes de grupo economico em uso (fazendas e cadastros), sem repetir."""
    conn = get_db()
    nomes = [r[0] for r in conn.execute(
        "SELECT grupo_economico FROM fazendas_dados WHERE COALESCE(grupo_economico, '') != ''"
        " UNION SELECT grupo_economico FROM solicitacoes_acesso WHERE COALESCE(grupo_economico, '') != ''").fetchall()]
    conn.close()
    vistos, saida = set(), []
    for n in sorted(nomes, key=str.lower):
        if n.strip().lower() not in vistos:
            vistos.add(n.strip().lower())
            saida.append(n.strip())
    return saida


# --- Fazendas no modelo unico (Gerenciar Clientes, pedido do Alan, 09/11/2026) ---

def get_fazendas_dados():
    conn = get_db()
    linhas = {r["site_name"]: dict(r) for r in conn.execute("SELECT * FROM fazendas_dados").fetchall()}
    conn.close()
    return linhas


def salvar_fazenda_dados(site_name, cidade, uf, culturas, area_ha):
    conn = get_db()
    conn.execute("INSERT INTO fazendas_dados (site_name, cidade, uf, culturas, area_ha, atualizado_em) VALUES (?, ?, ?, ?, ?, ?)"
                 " ON CONFLICT(site_name) DO UPDATE SET cidade = excluded.cidade, uf = excluded.uf,"
                 " culturas = excluded.culturas, area_ha = excluded.area_ha, atualizado_em = excluded.atualizado_em",
                 (site_name, cidade, uf, culturas, area_ha, _agora_cuiaba()))
    conn.commit()
    conn.close()


def salvar_grupo_fazenda_dados(site_name, grupo):
    conn = get_db()
    conn.execute("INSERT INTO fazendas_dados (site_name, grupo_economico, atualizado_em) VALUES (?, ?, ?)"
                 " ON CONFLICT(site_name) DO UPDATE SET grupo_economico = excluded.grupo_economico,"
                 " atualizado_em = excluded.atualizado_em", (site_name, grupo, _agora_cuiaba()))
    conn.commit()
    conn.close()


def atualizar_dados_ponto(ponto_id, cidade, uf, culturas, area_ha, area_preco_ha=None):
    conn = get_db()
    conn.execute("UPDATE cliente_pontos SET cidade = ?, uf = ?, culturas = ?, area_ha = ?,"
                 " area_preco_ha = COALESCE(?, area_preco_ha) WHERE id = ?",
                 (cidade, uf, culturas, area_ha, area_preco_ha, ponto_id))
    conn.commit()
    conn.close()


def vincular_fazenda(user_id, site_name, nome, lat, lon):
    """Liga uma fazenda que ja' existe (BioScout ou Mapas de Estudo) ao cadastro:
    vira uma fazenda do cliente (cliente_pontos, `vinculada`=1), com os dados
    que ela ja' tinha em fazendas_dados, liberada e recebendo o relatorio."""
    dados = get_fazendas_dados().get(site_name) or {}
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO cliente_pontos (user_id, nome, lat, lon, cultura, criado_em, site_name, vinculada, adicional_status,"
        " cidade, uf, culturas, area_ha) VALUES (?, ?, ?, ?, '', ?, ?, 1, 'incluida', ?, ?, ?, ?)",
        (user_id, nome, lat, lon, _agora_cuiaba(), site_name, dados.get("cidade"), dados.get("uf"),
         dados.get("culturas"), dados.get("area_ha")))
    conn.execute("DELETE FROM fazendas_dados WHERE site_name = ?", (site_name,))
    conn.commit()
    conn.close()
    liberar_fazenda_para_usuario(user_id, site_name)
    receber_relatorio_da_fazenda(user_id, site_name)
    return cur.lastrowid


def desvincular_fazenda(user_id, ponto_id):
    """Tira a fazenda vinculada do cadastro (a fazenda continua no site, com
    os dados dela de volta em fazendas_dados) e da' a permissao/relatorio."""
    ponto = get_cliente_ponto(user_id, ponto_id)
    if not ponto or not ponto.get("vinculada"):
        return None
    site = ponto["site_name"]
    salvar_fazenda_dados(site, ponto.get("cidade"), ponto.get("uf"), ponto.get("culturas"), ponto.get("area_ha"))
    conn = get_db()
    conn.execute("DELETE FROM cliente_pontos WHERE id = ?", (ponto_id,))
    row = conn.execute("SELECT id FROM sites WHERE site_name = ?", (site,)).fetchone()
    if row:
        conn.execute("DELETE FROM user_site_permissions WHERE user_id = ? AND site_id = ?", (user_id, row["id"]))
        conn.execute("DELETE FROM user_report_permissions WHERE user_id = ? AND site_id = ?", (user_id, row["id"]))
    conn.commit()
    conn.close()
    return site


# ---------------------------------------------------------------------------
# Inteligencia Fitossanitaria (etapa E1, aprovada pelo Alan em 09/12/2026; plano em
# PLANO_INTELIGENCIA_FITOSSANITARIA.md). Tabelas novas `fito_*`, sem mexer nas existentes.
# ---------------------------------------------------------------------------

# Campos numericos do modelo de doenca (os que a tela edita).
FITO_CAMPOS_NUMERICOS = (
    "temp_min", "temp_otima_min", "temp_otima_max", "temp_max", "ur_min", "chuva_molha_mm",
    "molhamento_min_h", "tolerancia_interrupcao_h", "janela_iih_dias", "decaimento_iih",
    "residual_padrao_dias", "chuva_lavagem_mm", "pressao_sem_monitoramento",
    "residual_biologico_dias", "lavagem_horas", "lavagem_corte",
)
# Protecao do fungicida (E5, regra do Alan, 10/12/2026; provisoria ate' a validacao agronomica -- P4): 14 dias de
# residual pro quimico e pro biologico, caindo de 100% a 0; chuva de 50 mm ou mais nas 96 h depois da aplicacao corta
# 30% da protecao que sobra.
FITO_PROTECAO_PADRAO = {"residual_padrao_dias": 14, "residual_biologico_dias": 14, "chuva_lavagem_mm": 50,
                        "lavagem_horas": 96, "lavagem_corte": 0.3}
FITO_CAMPOS_TEXTO = ("culturas", "fonte_cientifica", "observacao")
FITO_DOENCA_INICIAL = "Target Spot"  # mancha-alvo (Corynespora cassiicola)


def _criar_tabelas_fito(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS fito_modelo_doenca (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doenca_en TEXT NOT NULL,
            versao INTEGER NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1,
            modo TEXT NOT NULL DEFAULT 'sombra',
            culturas TEXT,
            temp_min REAL, temp_otima_min REAL, temp_otima_max REAL, temp_max REAL,
            ur_min REAL,
            chuva_molha_mm REAL,
            molhamento_min_h REAL,
            tolerancia_interrupcao_h REAL,
            agua_livre_inibe INTEGER NOT NULL DEFAULT 0,
            janela_iih_dias REAL,
            decaimento_iih REAL,
            residual_padrao_dias REAL,
            chuva_lavagem_mm REAL,
            faixas_irf TEXT, faixas_iih TEXT, pesos TEXT,
            fonte_cientifica TEXT,
            observacao TEXT,
            criado_em TEXT NOT NULL, criado_por TEXT,
            atualizado_em TEXT, atualizado_por TEXT,
            UNIQUE (doenca_en, versao)
        );

        CREATE TABLE IF NOT EXISTS fito_ponto_clima (
            chave TEXT PRIMARY KEY,
            tipo TEXT NOT NULL,
            lat REAL, lon REAL,
            descricao TEXT,
            atualizado_em TEXT
        );

        CREATE TABLE IF NOT EXISTS fito_site_clima (
            site_name TEXT PRIMARY KEY,
            ponto_principal TEXT NOT NULL,
            ponto_reserva TEXT,
            atualizado_em TEXT
        );

        CREATE TABLE IF NOT EXISTS fito_clima_diario (
            ponto_chave TEXT NOT NULL,
            data TEXT NOT NULL,
            origem TEXT NOT NULL,
            fonte TEXT,
            temp_media REAL, temp_min REAL, temp_max REAL,
            ur_media REAL, horas_ur90 INTEGER,
            chuva_mm REAL,
            horas_validas INTEGER NOT NULL DEFAULT 0,
            atualizado_em TEXT,
            PRIMARY KEY (ponto_chave, data)
        );

        CREATE TABLE IF NOT EXISTS fito_inoculo_diario (
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL,
            data TEXT NOT NULL,
            concentracao REAL,
            media_3d REAL, media_7d REAL,
            pressao REAL,
            tendencia TEXT,
            status_bioscout TEXT,
            origem TEXT NOT NULL,
            dias_sem_leitura INTEGER,
            limiar_atencao REAL, limiar_perigo REAL,
            atualizado_em TEXT,
            PRIMARY KEY (site_name, doenca_en, data)
        );

        CREATE TABLE IF NOT EXISTS fito_evento_infeccao (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL,
            modelo_id INTEGER,
            inicio TEXT NOT NULL,
            fim TEXT NOT NULL,
            duracao_h REAL, temp_media REAL, ur_media REAL, chuva_mm REAL,
            severidade REAL,
            origem TEXT NOT NULL,
            criado_em TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_fito_evento ON fito_evento_infeccao (site_name, doenca_en, fim);

        CREATE TABLE IF NOT EXISTS fito_indice_diario (
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL,
            data TEXT NOT NULL,
            modelo_id INTEGER,
            iih REAL, iih_faixa TEXT,
            irf REAL, irf_faixa TEXT,
            pressao_inoculo REAL,
            protecao REAL,
            horas_favoraveis REAL,
            severidade_dia REAL,
            qualidade TEXT,
            calculado_em TEXT,
            PRIMARY KEY (site_name, doenca_en, data)
        );

        CREATE TABLE IF NOT EXISTS fito_clima_horario (
            ponto_chave TEXT NOT NULL,
            data TEXT NOT NULL,
            horas TEXT NOT NULL,
            fonte TEXT,
            buscado_em TEXT,
            PRIMARY KEY (ponto_chave, data)
        );

        CREATE TABLE IF NOT EXISTS fito_registro_campo (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL,
            data TEXT NOT NULL,
            talhao TEXT,
            presente INTEGER NOT NULL,
            severidade REAL,
            estadio TEXT,
            observacao TEXT,
            criado_em TEXT,
            criado_por TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_fito_registro_campo ON fito_registro_campo (site_name, doenca_en, data);

        CREATE TABLE IF NOT EXISTS fito_acerto_resumo (
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL,
            faixa TEXT,
            previsoes INTEGER NOT NULL,
            com_evento INTEGER NOT NULL,
            ate TEXT,
            gravado_em TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_fito_acerto_resumo ON fito_acerto_resumo (site_name, doenca_en);

        CREATE TABLE IF NOT EXISTS fito_previsao_diaria (
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL,
            data_rodada TEXT NOT NULL,
            data_alvo TEXT NOT NULL,
            modelo_id INTEGER,
            dias_a_frente INTEGER,
            favorabilidade REAL, irf REAL, irf_faixa TEXT,
            horas_clima INTEGER, horas_favoraveis INTEGER, horas_so_chuva INTEGER,
            severidade REAL, chuva_mm REAL, chuva_prob REAL, confianca REAL,
            pressao REAL,
            protegido INTEGER,
            calculado_em TEXT,
            PRIMARY KEY (site_name, doenca_en, data_rodada, data_alvo)
        );

        CREATE TABLE IF NOT EXISTS fito_regra_alerta (
            codigo TEXT PRIMARY KEY,
            titulo TEXT NOT NULL,
            descricao TEXT,
            gravidade TEXT NOT NULL,
            tecnico INTEGER NOT NULL DEFAULT 0,
            parametros TEXT,
            ativo INTEGER NOT NULL DEFAULT 1,
            ordem INTEGER,
            atualizado_em TEXT, atualizado_por TEXT
        );

        CREATE TABLE IF NOT EXISTS fito_alerta (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_name TEXT NOT NULL,
            doenca_en TEXT NOT NULL DEFAULT '',
            regra_codigo TEXT NOT NULL,
            data TEXT NOT NULL,
            data_ultima TEXT NOT NULL,
            gravidade TEXT,
            tecnico INTEGER NOT NULL DEFAULT 0,
            mensagem TEXT,
            nivel REAL, nivel_max REAL, nivel_visto REAL,
            dados TEXT,
            estado TEXT NOT NULL DEFAULT 'aberto',
            condicao INTEGER NOT NULL DEFAULT 1,
            fim_condicao TEXT,
            reaberto INTEGER NOT NULL DEFAULT 0,
            aberto_em TEXT, atualizado_em TEXT,
            visto_em TEXT, visto_por TEXT,
            resolvido_em TEXT, resolvido_por TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_fito_alerta ON fito_alerta (site_name, doenca_en, regra_codigo, condicao);

        CREATE TABLE IF NOT EXISTS fito_processamento (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL,
            inicio TEXT NOT NULL,
            fim TEXT,
            situacao TEXT NOT NULL DEFAULT 'rodando',
            resumo TEXT,
            erros TEXT,
            disparado_por TEXT
        );
        """
    )
    # Doencas do Brasil (pedido do Alan, 10/12/2026): o modelo segue a germinacao/culturas de Doencas e Culturas
    # ate' alguem mudar essas condicoes aqui; doenca sem esporos no BioScout usa a pressao assumida.
    try:
        conn.execute("ALTER TABLE fito_modelo_doenca ADD COLUMN segue_cadastro INTEGER NOT NULL DEFAULT 1")
        conn.execute("UPDATE fito_modelo_doenca SET segue_cadastro = 0 WHERE atualizado_por IS NOT NULL")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE fito_modelo_doenca ADD COLUMN pressao_sem_monitoramento REAL DEFAULT 1")
    except sqlite3.OperationalError:
        pass
    for coluna in ("residual_biologico_dias REAL", "lavagem_horas REAL", "lavagem_corte REAL"):
        try:
            conn.execute(f"ALTER TABLE fito_modelo_doenca ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute("ALTER TABLE fito_previsao_diaria ADD COLUMN protecao REAL")
    except sqlite3.OperationalError:
        pass


def _semear_modelos_fito(conn):
    """Modelo da mancha-alvo, UMA vez (setting `fito_modelos_semeados`), em modo sombra. Parametros
    provisorios: a germinacao que o site ja' usa pra doenca (aba Doencas e Culturas), senao a de
    `_PESQUISA_GERMINACAO` (25-30 C, UR 90%, 12 h). Pendente P4 do plano (validacao agronomica)."""
    if conn.execute("SELECT 1 FROM app_settings WHERE key = 'fito_modelos_semeados'").fetchone():
        return
    linha = conn.execute(
        "SELECT germ_temp_min, germ_temp_max, germ_ur_min, germ_molhamento_horas, germ_agua_livre_inibe"
        " FROM disease_translations WHERE display_name_en = ?", (FITO_DOENCA_INICIAL,)).fetchone()
    linha = dict(linha) if linha else {}
    if not conn.execute("SELECT 1 FROM fito_modelo_doenca WHERE doenca_en = ?", (FITO_DOENCA_INICIAL,)).fetchone():
        conn.execute(
            "INSERT INTO fito_modelo_doenca (doenca_en, versao, ativo, modo, culturas, temp_min, temp_max, ur_min,"
            " chuva_molha_mm, molhamento_min_h, tolerancia_interrupcao_h, agua_livre_inibe, janela_iih_dias,"
            " fonte_cientifica, observacao, criado_em, criado_por) VALUES (?, 1, 1, 'sombra', ?, ?, ?, ?, 0.2, ?, 0, ?, 14, ?, ?, ?, ?)",
            (FITO_DOENCA_INICIAL, json.dumps(["Soja"], ensure_ascii=False),
             linha.get("germ_temp_min") if linha.get("germ_temp_min") is not None else 25,
             linha.get("germ_temp_max") if linha.get("germ_temp_max") is not None else 30,
             linha.get("germ_ur_min") if linha.get("germ_ur_min") is not None else 90,
             linha.get("germ_molhamento_horas") or 12,
             1 if linha.get("germ_agua_livre_inibe") else 0,
             "Provisório: parâmetros de germinação já usados no site para a mancha-alvo.",
             "Pendente P4 do plano: referência bibliográfica e validação agronômica.",
             _agora_cuiaba(), "sistema"))
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('fito_modelos_semeados', '1')")
    if not conn.execute("SELECT 1 FROM app_settings WHERE key = 'fito_protecao_padrao_v1'").fetchone():
        # E5: os modelos que ja' existiam ganham a regra de protecao do Alan nos campos vazios (uma vez).
        for campo, valor in FITO_PROTECAO_PADRAO.items():
            conn.execute(f"UPDATE fito_modelo_doenca SET {campo} = ? WHERE {campo} IS NULL", (valor,))
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('fito_protecao_padrao_v1', '1')")


def _semear_regras_alerta(conn):
    from inteligencia.alertas import REGRAS_PADRAO
    for ordem, r in enumerate(REGRAS_PADRAO):
        # E6: regras de alerta iniciais (so' as que faltam; as editadas na tela ficam como estao).
        conn.execute(
            "INSERT OR IGNORE INTO fito_regra_alerta (codigo, titulo, descricao, gravidade, tecnico, parametros, ativo,"
            " ordem) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
            (r["codigo"], r["titulo"], r["descricao"], r["gravidade"], r["tecnico"],
             json.dumps(r["parametros"]), ordem))


def _fito_modelo_dict(row):
    d = dict(row)
    try:
        d["culturas"] = json.loads(d.get("culturas") or "[]")
    except ValueError:
        d["culturas"] = []
    return d


# Germinacao sem copia (pedido do Alan, 10/12/2026): o modelo ATIVO que segue Doencas e Culturas nao guarda as
# condicoes de la' -- le na hora. `app` registra a fonte ({doenca_en: campos}); o valor gravado so' vale quando o
# cadastro esta' em branco (ultimo conhecido) ou quando o modelo foi ajustado na tela (deixa de seguir).
_fito_fonte_cadastro = [None]


def fito_definir_fonte_cadastro(funcao):
    _fito_fonte_cadastro[0] = funcao


def _fito_valores_do_cadastro(campos):
    """Condicoes do cadastro no formato do modelo, so' as que tem valor."""
    valores = {}
    for k in FITO_CAMPOS_CADASTRO:
        v = campos.get(k)
        if v is None or (k == "culturas" and not v):
            continue
        valores[k] = (1 if v else 0) if k == "agua_livre_inibe" else (sorted(v) if k == "culturas" else v)
    return valores


def _fito_com_cadastro(modelos):
    seguem = [m for m in modelos if m.get("ativo") and m.get("segue_cadastro")]
    if not seguem or not _fito_fonte_cadastro[0]:
        return modelos
    cadastro = _fito_fonte_cadastro[0]()
    for m in seguem:
        c = cadastro.get(m["doenca_en"]) or {}
        m.update(_fito_valores_do_cadastro(c))
        m["origem_cadastro"], m["busca_cadastro"], m["horas_ur"] = c.get("origem"), c.get("busca"), c.get("horas_ur")
    return modelos


def fito_modelos(doenca_en=None, so_ativos=False):
    sql, args = "SELECT * FROM fito_modelo_doenca WHERE 1 = 1", []
    if doenca_en:
        sql += " AND doenca_en = ?"
        args.append(doenca_en)
    if so_ativos:
        sql += " AND ativo = 1"
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY doenca_en, versao DESC", args).fetchall()
    conn.close()
    return _fito_com_cadastro([_fito_modelo_dict(r) for r in rows])


def fito_modelo(modelo_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM fito_modelo_doenca WHERE id = ?", (modelo_id,)).fetchone()
    conn.close()
    return _fito_com_cadastro([_fito_modelo_dict(row)])[0] if row else None


def fito_atualizar_modelo(modelo_id, campos, por=None):
    """Grava os campos editados na versao (so' os conhecidos)."""
    validos = {k: v for k, v in campos.items()
               if k in FITO_CAMPOS_NUMERICOS + FITO_CAMPOS_TEXTO + ("agua_livre_inibe", "segue_cadastro")}
    if "culturas" in validos:
        validos["culturas"] = json.dumps(validos["culturas"] or [], ensure_ascii=False)
    if not validos:
        return
    validos["atualizado_em"], validos["atualizado_por"] = _agora_cuiaba(), por
    conn = get_db()
    conn.execute(f"UPDATE fito_modelo_doenca SET {', '.join(f'{k} = ?' for k in validos)} WHERE id = ?",
                 (*validos.values(), modelo_id))
    conn.commit()
    conn.close()


FITO_CAMPOS_CADASTRO = ("temp_min", "temp_max", "ur_min", "molhamento_min_h", "agua_livre_inibe", "culturas")


def fito_sincronizar_doencas(cadastro):
    """Um modelo ativo por doenca do Brasil (pedido do Alan, 10/12/2026). `cadastro` = {doenca_en: {temp_min,
    temp_max, ur_min, molhamento_min_h, agua_livre_inibe, culturas, origem}} vindo de Doencas e Culturas. Doenca sem
    modelo ganha a versao 1 (sombra, seguindo o cadastro); o modelo ativo que segue o cadastro nao guarda copia
    (`_fito_com_cadastro` le na hora): o que o cadastro tem e' apagado da linha, o que esta' em branco la' fica como
    ultimo valor conhecido. Devolve {"criados": n, "limpos": n}."""
    conn = get_db()
    ativos = {r["doenca_en"]: dict(r) for r in conn.execute("SELECT * FROM fito_modelo_doenca WHERE ativo = 1")}
    com_modelo = {r[0] for r in conn.execute("SELECT DISTINCT doenca_en FROM fito_modelo_doenca")}
    criados = limpos = 0
    agora = _agora_cuiaba()
    for doenca_en, campos in cadastro.items():
        fonte = ("Provisório: germinação da pesquisa do site (Doenças e Culturas em branco)."
                 if campos.get("origem") == "pesquisa" else "Provisório: germinação cadastrada em Doenças e Culturas.")
        if doenca_en not in com_modelo:
            conn.execute(
                "INSERT INTO fito_modelo_doenca (doenca_en, versao, ativo, modo, culturas, chuva_molha_mm,"
                " tolerancia_interrupcao_h, agua_livre_inibe, janela_iih_dias, pressao_sem_monitoramento,"
                f" segue_cadastro, fonte_cientifica, observacao, criado_em, criado_por, {', '.join(FITO_PROTECAO_PADRAO)})"
                f" VALUES (?, 1, 1, 'sombra', '[]', 0.2, 0, 0, 14, 1, 1, ?, ?, ?, 'sistema'{', ?' * len(FITO_PROTECAO_PADRAO)})",
                (doenca_en, fonte, "Pendente P4 do plano: referência bibliográfica e validação agronômica.", agora,
                 *FITO_PROTECAO_PADRAO.values()))
            criados += 1
            continue
        atual = ativos.get(doenca_en)
        if not atual or not atual.get("segue_cadastro"):
            continue
        vazio = {"culturas": "[]", "agua_livre_inibe": 0}
        copia = [k for k in _fito_valores_do_cadastro(campos) if atual.get(k) not in (None, vazio.get(k))]
        if copia:
            conn.execute(f"UPDATE fito_modelo_doenca SET {', '.join(f'{k} = ?' for k in copia)} WHERE id = ?",
                         (*(vazio.get(k) for k in copia), atual["id"]))
            limpos += 1
    conn.commit()
    conn.close()
    return {"criados": criados, "limpos": limpos}


def fito_nova_versao(modelo_id, por=None):
    """Copia a versao na proxima (ativa) e desativa as outras da doenca. Devolve o id novo."""
    conn = get_db()
    atual = conn.execute("SELECT * FROM fito_modelo_doenca WHERE id = ?", (modelo_id,)).fetchone()
    if not atual:
        conn.close()
        return None
    atual = dict(atual)
    if atual.get("ativo") and atual.get("segue_cadastro"):
        # A versao que vai pro historico guarda as condicoes daquele momento (so' a ativa fica sem copia).
        efetivo = fito_modelo(modelo_id)
        guardar = {k: (json.dumps(efetivo[k], ensure_ascii=False) if k == "culturas" else efetivo[k])
                   for k in FITO_CAMPOS_CADASTRO}
        conn.execute(f"UPDATE fito_modelo_doenca SET {', '.join(f'{k} = ?' for k in guardar)}, segue_cadastro = 0"
                     " WHERE id = ?", (*guardar.values(), modelo_id))
        atual.update(guardar)
    proxima = conn.execute("SELECT MAX(versao) FROM fito_modelo_doenca WHERE doenca_en = ?",
                           (atual["doenca_en"],)).fetchone()[0] + 1
    for k in ("id", "atualizado_em", "atualizado_por"):
        atual.pop(k)
    atual.update(versao=proxima, ativo=1, criado_em=_agora_cuiaba(), criado_por=por)
    conn.execute("UPDATE fito_modelo_doenca SET ativo = 0 WHERE doenca_en = ?", (atual["doenca_en"],))
    cur = conn.execute(f"INSERT INTO fito_modelo_doenca ({', '.join(atual)}) VALUES ({', '.join('?' * len(atual))})",
                       tuple(atual.values()))
    conn.commit()
    novo = cur.lastrowid
    conn.close()
    return novo


def fito_gravar_pontos(pontos, ligacoes):
    """`pontos` = [{chave, tipo, lat, lon, descricao}]; `ligacoes` = {site: (principal, reserva)}. Fazenda que
    saiu da lista perde a ligacao (o clima diario do ponto fica)."""
    agora = _agora_cuiaba()
    conn = get_db()
    for p in pontos:
        conn.execute(
            "INSERT INTO fito_ponto_clima (chave, tipo, lat, lon, descricao, atualizado_em) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(chave) DO UPDATE SET tipo = excluded.tipo, lat = excluded.lat, lon = excluded.lon,"
            " descricao = excluded.descricao, atualizado_em = excluded.atualizado_em",
            (p["chave"], p["tipo"], p.get("lat"), p.get("lon"), p.get("descricao"), agora))
    conn.execute("DELETE FROM fito_site_clima")
    conn.executemany("INSERT INTO fito_site_clima (site_name, ponto_principal, ponto_reserva, atualizado_em)"
                     " VALUES (?, ?, ?, ?)", [(s, pr, rs, agora) for s, (pr, rs) in ligacoes.items()])
    conn.commit()
    conn.close()


def fito_site_clima():
    conn = get_db()
    rows = conn.execute("SELECT * FROM fito_site_clima ORDER BY site_name").fetchall()
    conn.close()
    return {r["site_name"]: dict(r) for r in rows}


def fito_pontos_clima():
    conn = get_db()
    rows = conn.execute("SELECT * FROM fito_ponto_clima").fetchall()
    conn.close()
    return {r["chave"]: dict(r) for r in rows}


_FITO_CLIMA_COLUNAS = ("ponto_chave", "data", "origem", "fonte", "temp_media", "temp_min", "temp_max",
                       "ur_media", "horas_ur90", "chuva_mm", "horas_validas", "atualizado_em")


def fito_gravar_clima_diario(linhas):
    """Grava (substitui) os dias. Idempotente: a chave e' (ponto, data)."""
    if not linhas:
        return 0
    agora = _agora_cuiaba()
    conn = get_db()
    conn.executemany(
        f"INSERT OR REPLACE INTO fito_clima_diario ({', '.join(_FITO_CLIMA_COLUNAS)})"
        f" VALUES ({', '.join('?' * len(_FITO_CLIMA_COLUNAS))})",
        [tuple({**l, "atualizado_em": agora}.get(c) for c in _FITO_CLIMA_COLUNAS) for l in linhas])
    conn.commit()
    conn.close()
    return len(linhas)


def fito_clima_diario(ponto_chave, inicio=None, fim=None):
    sql, args = "SELECT * FROM fito_clima_diario WHERE ponto_chave = ?", [ponto_chave]
    if inicio:
        sql += " AND data >= ?"
        args.append(inicio)
    if fim:
        sql += " AND data <= ?"
        args.append(fim)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY data", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fito_resumo_clima():
    """{ponto: {dias, primeiro, ultimo, ultimo_medido}} -- quantos dias de clima diario cada ponto tem."""
    conn = get_db()
    rows = conn.execute(
        "SELECT ponto_chave, COUNT(*) AS dias, MIN(data) AS primeiro, MAX(data) AS ultimo,"
        " MAX(CASE WHEN origem != 'previsto' THEN data END) AS ultimo_observado, MAX(atualizado_em) AS atualizado_em"
        " FROM fito_clima_diario GROUP BY ponto_chave").fetchall()
    conn.close()
    return {r["ponto_chave"]: dict(r) for r in rows}


_FITO_INOCULO_COLUNAS = ("site_name", "doenca_en", "data", "concentracao", "media_3d", "media_7d", "pressao",
                         "tendencia", "status_bioscout", "origem", "dias_sem_leitura", "limiar_atencao",
                         "limiar_perigo", "atualizado_em")


def fito_gravar_inoculo(linhas):
    """Grava (substitui) os dias de pressao de inoculo. Idempotente: a chave e' (fazenda, doenca, data)."""
    if not linhas:
        return 0
    agora = _agora_cuiaba()
    conn = get_db()
    conn.executemany(
        f"INSERT OR REPLACE INTO fito_inoculo_diario ({', '.join(_FITO_INOCULO_COLUNAS)})"
        f" VALUES ({', '.join('?' * len(_FITO_INOCULO_COLUNAS))})",
        [tuple({**l, "atualizado_em": agora}.get(c) for c in _FITO_INOCULO_COLUNAS) for l in linhas])
    conn.commit()
    conn.close()
    return len(linhas)


def fito_inoculo(site_name, doenca_en, inicio=None, fim=None):
    sql, args = "SELECT * FROM fito_inoculo_diario WHERE site_name = ? AND doenca_en = ?", [site_name, doenca_en]
    if inicio:
        sql += " AND data >= ?"
        args.append(inicio)
    if fim:
        sql += " AND data <= ?"
        args.append(fim)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY data", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fito_resumo_inoculo():
    """{(fazenda, doenca): {dias, primeiro, ultimo, ultima_leitura, leituras}}."""
    conn = get_db()
    rows = conn.execute(
        "SELECT site_name, doenca_en, COUNT(*) AS dias, MIN(data) AS primeiro, MAX(data) AS ultimo,"
        " MAX(CASE WHEN origem != 'sem_leitura' THEN data END) AS ultima_leitura,"
        " SUM(CASE WHEN origem != 'sem_leitura' THEN 1 ELSE 0 END) AS leituras"
        " FROM fito_inoculo_diario GROUP BY site_name, doenca_en").fetchall()
    conn.close()
    return {(r["site_name"], r["doenca_en"]): dict(r) for r in rows}


_FITO_EVENTO_COLUNAS = ("site_name", "doenca_en", "modelo_id", "inicio", "fim", "duracao_h", "temp_media",
                        "ur_media", "chuva_mm", "severidade", "origem", "criado_em")


def fito_gravar_eventos(site_name, doenca_en, modelo_id, eventos, desde=None):
    """Troca os eventos da fazenda e doenca que terminam a partir de `desde` (None = todos) pelos `eventos`
    recalculados (so' os que terminam a partir de `desde`). Previstos antigos saem sempre."""
    agora = _agora_cuiaba()
    if desde:
        eventos = [e for e in eventos if e["fim"] >= desde]
    conn = get_db()
    sql, args = "DELETE FROM fito_evento_infeccao WHERE site_name = ? AND doenca_en = ?", [site_name, doenca_en]
    if desde:
        sql += " AND (fim >= ? OR origem = 'previsto')"
        args.append(desde)
    conn.execute(sql, args)
    conn.executemany(
        f"INSERT INTO fito_evento_infeccao ({', '.join(_FITO_EVENTO_COLUNAS)})"
        f" VALUES ({', '.join('?' * len(_FITO_EVENTO_COLUNAS))})",
        [tuple({**e, "site_name": site_name, "doenca_en": doenca_en, "modelo_id": modelo_id,
                "criado_em": agora}.get(c) for c in _FITO_EVENTO_COLUNAS) for e in eventos])
    conn.commit()
    conn.close()
    return len(eventos)


def fito_eventos(site_name, doenca_en, desde=None):
    sql, args = "SELECT * FROM fito_evento_infeccao WHERE site_name = ? AND doenca_en = ?", [site_name, doenca_en]
    if desde:
        sql += " AND fim >= ?"
        args.append(desde)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY inicio", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


_FITO_INDICE_COLUNAS = ("site_name", "doenca_en", "data", "modelo_id", "iih", "iih_faixa", "irf", "irf_faixa",
                        "pressao_inoculo", "protecao", "horas_favoraveis", "severidade_dia", "qualidade",
                        "calculado_em")


def fito_gravar_indices(linhas):
    if not linhas:
        return 0
    agora = _agora_cuiaba()
    conn = get_db()
    conn.executemany(
        f"INSERT OR REPLACE INTO fito_indice_diario ({', '.join(_FITO_INDICE_COLUNAS)})"
        f" VALUES ({', '.join('?' * len(_FITO_INDICE_COLUNAS))})",
        [tuple({**l, "calculado_em": agora}.get(c) for c in _FITO_INDICE_COLUNAS) for l in linhas])
    conn.commit()
    conn.close()
    return len(linhas)


def fito_indices(site_name, doenca_en, inicio=None, fim=None):
    sql, args = "SELECT * FROM fito_indice_diario WHERE site_name = ? AND doenca_en = ?", [site_name, doenca_en]
    if inicio:
        sql += " AND data >= ?"
        args.append(inicio)
    if fim:
        sql += " AND data <= ?"
        args.append(fim)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY data", args).fetchall()
    conn.close()
    resultado = []
    for r in rows:
        d = dict(r)
        try:
            d["qualidade"] = json.loads(d["qualidade"]) if d["qualidade"] else {}
        except ValueError:
            d["qualidade"] = {}
        resultado.append(d)
    return resultado


def fito_resumo_indices():
    """{(fazenda, doenca): {dias, ultimo, iih (do ultimo dia), eventos}}."""
    conn = get_db()
    rows = conn.execute(
        "SELECT i.site_name, i.doenca_en, COUNT(*) AS dias, MAX(i.data) AS ultimo,"
        " (SELECT iih FROM fito_indice_diario j WHERE j.site_name = i.site_name AND j.doenca_en = i.doenca_en"
        "  ORDER BY j.data DESC LIMIT 1) AS iih,"
        " (SELECT iih_faixa FROM fito_indice_diario j WHERE j.site_name = i.site_name AND j.doenca_en = i.doenca_en"
        "  ORDER BY j.data DESC LIMIT 1) AS iih_faixa,"
        " (SELECT irf FROM fito_indice_diario j WHERE j.site_name = i.site_name AND j.doenca_en = i.doenca_en"
        "  ORDER BY j.data DESC LIMIT 1) AS irf,"
        " (SELECT irf_faixa FROM fito_indice_diario j WHERE j.site_name = i.site_name AND j.doenca_en = i.doenca_en"
        "  ORDER BY j.data DESC LIMIT 1) AS irf_faixa,"
        " (SELECT COUNT(*) FROM fito_evento_infeccao e WHERE e.site_name = i.site_name AND e.doenca_en = i.doenca_en"
        "  AND e.origem = 'observado') AS eventos"
        " FROM fito_indice_diario i GROUP BY i.site_name, i.doenca_en").fetchall()
    conn.close()
    return {(r["site_name"], r["doenca_en"]): dict(r) for r in rows}


def fito_painel_fazenda(site_name, eventos_desde):
    """Painel das doencas de uma fazenda: {doenca: {"inoculo": ultima linha de fito_inoculo_diario, "indice": ultima
    de fito_indice_diario (qualidade ja' lida), "eventos": observados que terminam desde `eventos_desde`}}."""
    conn = get_db()
    painel = {}
    for r in conn.execute(
            "SELECT * FROM fito_inoculo_diario i WHERE site_name = ? AND data = (SELECT MAX(data) FROM"
            " fito_inoculo_diario j WHERE j.site_name = i.site_name AND j.doenca_en = i.doenca_en)", (site_name,)):
        painel.setdefault(r["doenca_en"], {})["inoculo"] = dict(r)
    for r in conn.execute(
            "SELECT * FROM fito_indice_diario i WHERE site_name = ? AND data = (SELECT MAX(data) FROM"
            " fito_indice_diario j WHERE j.site_name = i.site_name AND j.doenca_en = i.doenca_en)", (site_name,)):
        d = dict(r)
        try:
            d["qualidade"] = json.loads(d.get("qualidade") or "{}")
        except ValueError:
            d["qualidade"] = {}
        painel.setdefault(r["doenca_en"], {})["indice"] = d
    for r in conn.execute(
            "SELECT doenca_en, COUNT(*) AS n FROM fito_evento_infeccao WHERE site_name = ? AND origem = 'observado'"
            " AND fim >= ? GROUP BY doenca_en", (site_name, eventos_desde)):
        painel.setdefault(r["doenca_en"], {})["eventos"] = r["n"]
    conn.close()
    return painel


_FITO_PREVISAO_COLUNAS = ("site_name", "doenca_en", "data_rodada", "data_alvo", "modelo_id", "dias_a_frente",
                          "favorabilidade", "irf", "irf_faixa", "horas_clima", "horas_favoraveis", "horas_so_chuva",
                          "severidade", "chuva_mm", "chuva_prob", "confianca", "pressao", "protegido", "protecao",
                          "calculado_em")


def fito_gravar_previsao(linhas):
    """Previsao de uma rodada (substitui a do mesmo dia de rodada; as de rodadas anteriores ficam, pra comparar
    com o que aconteceu)."""
    if not linhas:
        return 0
    agora = _agora_cuiaba()
    conn = get_db()
    conn.executemany(
        f"INSERT OR REPLACE INTO fito_previsao_diaria ({', '.join(_FITO_PREVISAO_COLUNAS)})"
        f" VALUES ({', '.join('?' * len(_FITO_PREVISAO_COLUNAS))})",
        [tuple({**l, "calculado_em": agora}.get(c) for c in _FITO_PREVISAO_COLUNAS) for l in linhas])
    conn.commit()
    conn.close()
    return len(linhas)


def fito_previsao(site_name, doenca_en, data_rodada=None):
    """Previsao da rodada `data_rodada` (None = a mais recente)."""
    conn = get_db()
    if data_rodada is None:
        row = conn.execute("SELECT MAX(data_rodada) FROM fito_previsao_diaria WHERE site_name = ? AND doenca_en = ?",
                           (site_name, doenca_en)).fetchone()
        data_rodada = row[0] if row else None
    rows = conn.execute(
        "SELECT * FROM fito_previsao_diaria WHERE site_name = ? AND doenca_en = ? AND data_rodada = ?"
        " ORDER BY data_alvo", (site_name, doenca_en, data_rodada)).fetchall() if data_rodada else []
    conn.close()
    return [dict(r) for r in rows]


_FITO_ACERTO_SQL = (
    "SELECT p.site_name AS site_name, p.doenca_en AS doenca_en, p.irf_faixa AS faixa, COUNT(*) AS previsoes,"
    " SUM(CASE WHEN i.severidade_dia > 0 THEN 1 ELSE 0 END) AS com_evento"
    " FROM fito_previsao_diaria p JOIN fito_indice_diario i ON i.site_name = p.site_name"
    " AND i.doenca_en = p.doenca_en AND i.data = p.data_alvo WHERE p.data_alvo < ?"
    " GROUP BY p.site_name, p.doenca_en, p.irf_faixa")


def fito_acerto_previsoes(antes_de, site_name=None, doenca_en=None):
    """Acerto por faixa do IRF previsto pro dia: {faixa: {previsoes, com_evento}} -- previsoes de dias ja' passados
    (data_alvo < antes_de) com o dia calculado; "com evento" = evento observado terminou naquele dia. Soma o
    detalhe ainda guardado com o resumo das previsoes ja' apagadas (`fito_limpar_previsoes`)."""
    filtro, args = "", []
    if site_name:
        filtro += " AND site_name = ?"
        args.append(site_name)
    if doenca_en:
        filtro += " AND doenca_en = ?"
        args.append(doenca_en)
    conn = get_db()
    rows = conn.execute(
        f"SELECT faixa, SUM(previsoes) AS previsoes, SUM(com_evento) AS com_evento FROM ({_FITO_ACERTO_SQL}"
        f" UNION ALL SELECT site_name, doenca_en, faixa, previsoes, com_evento FROM fito_acerto_resumo)"
        f" WHERE 1 = 1{filtro} GROUP BY faixa", [antes_de, *args]).fetchall()
    conn.close()
    return {r["faixa"]: {"previsoes": r["previsoes"], "com_evento": r["com_evento"] or 0} for r in rows}


FITO_PREVISAO_DIAS_DETALHE = 30


def fito_limpar_previsoes(antes_de):
    """Previsoes com dia alvo antes de `antes_de` viram uma linha de resumo do acerto (fazenda, doenca, faixa) e o
    detalhe e' apagado (pedido do Alan, 10/12/2026: a tabela crescia ~5 linhas por fazenda e doenca por dia).
    Devolve quantas linhas de detalhe sairam."""
    conn = get_db()
    resumo = conn.execute(_FITO_ACERTO_SQL, (antes_de,)).fetchall()
    agora = _agora_cuiaba()
    conn.executemany(
        "INSERT INTO fito_acerto_resumo (site_name, doenca_en, faixa, previsoes, com_evento, ate, gravado_em)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(r["site_name"], r["doenca_en"], r["faixa"], r["previsoes"], r["com_evento"] or 0, antes_de, agora)
         for r in resumo])
    apagadas = conn.execute("DELETE FROM fito_previsao_diaria WHERE data_alvo < ?", (antes_de,)).rowcount
    conn.commit()
    conn.close()
    return apagadas


def fito_gravar_clima_horario(ponto_chave, horas, fonte):
    """Clima horario de dias que o arquivo de clima (`open_meteo_diario.json`, 400 dias) nao tem -- buscado na base
    de arquivo da Open-Meteo pra Inteligencia (10/12/2026). `horas` = {"AAAA-MM-DDTHH:MM": [temp, ur, chuva,
    vento]}; uma linha por dia. Devolve quantos dias."""
    por_dia = {}
    for t, v in horas.items():
        por_dia.setdefault(t[:10], {})[t[11:13]] = v
    if not por_dia:
        return 0
    agora = _agora_cuiaba()
    conn = get_db()
    conn.executemany(
        "INSERT OR REPLACE INTO fito_clima_horario (ponto_chave, data, horas, fonte, buscado_em) VALUES (?, ?, ?, ?, ?)",
        [(ponto_chave, dia, json.dumps(h, separators=(",", ":")), fonte, agora) for dia, h in por_dia.items()])
    conn.commit()
    conn.close()
    return len(por_dia)


def fito_clima_horario(ponto_chave):
    """{"AAAA-MM-DDTHH:00": [temp, ur, chuva, vento]} guardado do ponto."""
    conn = get_db()
    rows = conn.execute("SELECT data, horas FROM fito_clima_horario WHERE ponto_chave = ?", (ponto_chave,)).fetchall()
    conn.close()
    horas = {}
    for r in rows:
        for hh, v in json.loads(r["horas"]).items():
            horas[f"{r['data']}T{hh}:00"] = v
    return horas


def fito_dias_clima_horario():
    """{ponto_chave: set(dias)} ja' guardados."""
    conn = get_db()
    rows = conn.execute("SELECT ponto_chave, data FROM fito_clima_horario").fetchall()
    conn.close()
    dias = {}
    for r in rows:
        dias.setdefault(r["ponto_chave"], set()).add(r["data"])
    return dias


def fito_criar_registro_campo(site_name, doenca_en, data, presente, talhao=None, severidade=None, estadio=None,
                              observacao=None, por=None):
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO fito_registro_campo (site_name, doenca_en, data, talhao, presente, severidade, estadio,"
        " observacao, criado_em, criado_por) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (site_name, doenca_en, data, talhao or None, 1 if presente else 0, severidade, estadio or None,
         observacao or None, _agora_cuiaba(), por))
    conn.commit()
    novo = cur.lastrowid
    conn.close()
    return novo


def fito_registros_campo(site_name=None, doenca_en=None):
    sql, args = "SELECT * FROM fito_registro_campo WHERE 1 = 1", []
    if site_name:
        sql += " AND site_name = ?"
        args.append(site_name)
    if doenca_en:
        sql += " AND doenca_en = ?"
        args.append(doenca_en)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY data DESC, id DESC", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fito_registro_campo(registro_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM fito_registro_campo WHERE id = ?", (registro_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def fito_excluir_registro_campo(registro_id):
    conn = get_db()
    conn.execute("DELETE FROM fito_registro_campo WHERE id = ?", (registro_id,))
    conn.commit()
    conn.close()


def fito_indices_todos(doenca_en=None):
    """Todas as linhas de `fito_indice_diario` (da doenca, se dada), ordenadas por fazenda e dia."""
    sql, args = "SELECT * FROM fito_indice_diario", []
    if doenca_en:
        sql += " WHERE doenca_en = ?"
        args.append(doenca_en)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY site_name, doenca_en, data", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fito_inoculo_todos(doenca_en=None):
    sql, args = "SELECT * FROM fito_inoculo_diario", []
    if doenca_en:
        sql += " WHERE doenca_en = ?"
        args.append(doenca_en)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY site_name, doenca_en, data", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fito_base_analise(doenca_en=None):
    """Uma linha por fazenda x doenca x dia (indice do motor) com o clima do ponto principal, o inoculo e o
    registro de campo do dia -- base pra analise fora do site (CSV)."""
    clima = ", ".join(f"COALESCE(c.{k}, c2.{k}) AS {k}" for k in
                      ("temp_media", "temp_min", "temp_max", "ur_media", "horas_ur90", "chuva_mm"))
    sql = ("SELECT i.site_name, i.doenca_en, i.data, COALESCE(c.origem, c2.origem) AS clima_origem, " + clima + ","
           " o.concentracao, o.media_7d, o.status_bioscout, o.origem AS esporos_origem,"
           " i.pressao_inoculo, i.horas_favoraveis, i.severidade_dia, i.iih, i.iih_faixa, i.irf, i.irf_faixa,"
           " (SELECT MAX(r.presente) FROM fito_registro_campo r WHERE r.site_name = i.site_name"
           "  AND r.doenca_en = i.doenca_en AND r.data = i.data) AS campo_presente,"
           " (SELECT MAX(r.severidade) FROM fito_registro_campo r WHERE r.site_name = i.site_name"
           "  AND r.doenca_en = i.doenca_en AND r.data = i.data) AS campo_severidade"
           " FROM fito_indice_diario i"
           " LEFT JOIN fito_site_clima s ON s.site_name = i.site_name"
           " LEFT JOIN fito_clima_diario c ON c.ponto_chave = s.ponto_principal AND c.data = i.data"
           " LEFT JOIN fito_clima_diario c2 ON c2.ponto_chave = s.ponto_reserva AND c2.data = i.data"
           " LEFT JOIN fito_inoculo_diario o ON o.site_name = i.site_name AND o.doenca_en = i.doenca_en"
           " AND o.data = i.data")
    args = []
    if doenca_en:
        sql += " WHERE i.doenca_en = ?"
        args.append(doenca_en)
    conn = get_db()
    cur = conn.execute(sql + " ORDER BY i.site_name, i.doenca_en, i.data", args)
    colunas = [d[0] for d in cur.description]
    for row in cur:
        yield dict(zip(colunas, row))
    conn.close()


def fito_iniciar_processamento(tipo, disparado_por=None):
    conn = get_db()
    # So' roda um por vez (trava em inteligencia.processamento): o que ficou "rodando" caiu com o servidor.
    conn.execute("UPDATE fito_processamento SET situacao = 'interrompido' WHERE situacao = 'rodando'")
    cur = conn.execute("INSERT INTO fito_processamento (tipo, inicio, disparado_por) VALUES (?, ?, ?)",
                       (tipo, _agora_cuiaba(), disparado_por))
    conn.commit()
    novo = cur.lastrowid
    conn.close()
    return novo


def fito_finalizar_processamento(proc_id, resumo, erros=None):
    conn = get_db()
    conn.execute("UPDATE fito_processamento SET fim = ?, situacao = ?, resumo = ?, erros = ? WHERE id = ?",
                 (_agora_cuiaba(), "com_erros" if erros else "ok", json.dumps(resumo, ensure_ascii=False),
                  json.dumps(erros, ensure_ascii=False) if erros else None, proc_id))
    conn.commit()
    conn.close()


def fito_processamentos(limite=10):
    conn = get_db()
    rows = conn.execute("SELECT * FROM fito_processamento ORDER BY id DESC LIMIT ?", (limite,)).fetchall()
    conn.close()
    resultado = []
    for r in rows:
        d = dict(r)
        for campo in ("resumo", "erros"):
            try:
                d[campo] = json.loads(d[campo]) if d[campo] else None
            except ValueError:
                pass
        resultado.append(d)
    return resultado


# ---------------- E6: alertas inteligentes ----------------

def fito_regras_alerta():
    from inteligencia.alertas import REGRAS_PADRAO
    padrao = {r["codigo"]: r for r in REGRAS_PADRAO}
    conn = get_db()
    rows = conn.execute("SELECT * FROM fito_regra_alerta ORDER BY ordem, codigo").fetchall()
    conn.close()
    regras = []
    for r in rows:
        d = dict(r)
        try:
            d["parametros"] = json.loads(d["parametros"] or "{}")
        except ValueError:
            d["parametros"] = {}
        # parametro novo de uma regra antiga entra com o padrao
        d["parametros"] = {**(padrao.get(d["codigo"]) or {}).get("parametros", {}), **d["parametros"]}
        regras.append(d)
    return regras


def fito_atualizar_regra_alerta(codigo, ativo, gravidade, parametros, por=None):
    conn = get_db()
    conn.execute(
        "UPDATE fito_regra_alerta SET ativo = ?, gravidade = ?, parametros = ?, atualizado_em = ?, atualizado_por = ?"
        " WHERE codigo = ?", (1 if ativo else 0, gravidade, json.dumps(parametros), _agora_cuiaba(), por, codigo))
    conn.commit()
    conn.close()


def fito_dados_alertas(inicio, fim):
    """O que as regras de alerta precisam de `inicio` a `fim` (inoculo e eventos com 14 dias antes):
    {"indices": {(fazenda, doenca): {dia: linha}}, "inoculo": {...}, "eventos": {(fazenda, doenca): [observados]},
    "previsao": {(fazenda, doenca, dia da rodada): [dias alvo]}}."""
    antes = (datetime.strptime(inicio, "%Y-%m-%d") - timedelta(days=14)).date().isoformat()
    conn = get_db()
    dados = {"indices": {}, "inoculo": {}, "eventos": {}, "previsao": {}}
    for r in conn.execute("SELECT site_name, doenca_en, data, iih, iih_faixa, protecao, qualidade FROM"
                          " fito_indice_diario WHERE data BETWEEN ? AND ?", (inicio, fim)):
        d = dict(r)
        try:
            d["qualidade"] = json.loads(d["qualidade"] or "{}")
        except ValueError:
            d["qualidade"] = {}
        dados["indices"].setdefault((r["site_name"], r["doenca_en"]), {})[r["data"]] = d
    for r in conn.execute("SELECT site_name, doenca_en, data, tendencia, origem, status_bioscout, dias_sem_leitura,"
                          " media_3d, media_7d FROM fito_inoculo_diario WHERE data BETWEEN ? AND ?", (antes, fim)):
        dados["inoculo"].setdefault((r["site_name"], r["doenca_en"]), {})[r["data"]] = dict(r)
    for r in conn.execute("SELECT site_name, doenca_en, inicio, fim, duracao_h, severidade FROM fito_evento_infeccao"
                          " WHERE origem = 'observado' AND fim >= ? AND fim < ?", (antes, fim + "T99")):
        dados["eventos"].setdefault((r["site_name"], r["doenca_en"]), []).append(dict(r))
    for r in conn.execute("SELECT site_name, doenca_en, data_rodada, data_alvo, dias_a_frente, irf, irf_faixa, protecao,"
                          " favorabilidade FROM fito_previsao_diaria WHERE data_rodada BETWEEN ? AND ?", (inicio, fim)):
        dados["previsao"].setdefault((r["site_name"], r["doenca_en"], r["data_rodada"]), []).append(dict(r))
    conn.close()
    return dados


def fito_ultimo_dia_indices():
    conn = get_db()
    row = conn.execute("SELECT MAX(data) FROM fito_indice_diario").fetchone()
    conn.close()
    return row[0] if row else None


def fito_apagar_alertas():
    conn = get_db()
    conn.execute("DELETE FROM fito_alerta")
    conn.commit()
    conn.close()


def fito_aplicar_alertas(dia, candidatos):
    """Deduplicacao (dias em ordem): alerta com a condicao ainda valendo e' atualizado, nunca repetido; condicao que
    acabou = resolvido pelo sistema; visto ou resolvido na mao que PIORA (nivel acima do que estava quando foi
    visto) volta a aberto. Refazer o mesmo dia e' seguro: o que o sistema resolveu nesse dia volta, o que foi aberto
    nesse dia e nao vale mais sai. Devolve (novos, resolvidos)."""
    agora = _agora_cuiaba()
    conn = get_db()
    existentes = {}
    for r in conn.execute("SELECT * FROM fito_alerta WHERE condicao = 1 OR (condicao = 0 AND fim_condicao = ?)",
                          (dia,)):
        existentes[(r["site_name"], r["doenca_en"], r["regra_codigo"])] = dict(r)
    novos = resolvidos = 0
    vistos = set()
    for c in candidatos:
        chave = (c["site_name"], c["doenca_en"], c["regra_codigo"])
        vistos.add(chave)
        dados = json.dumps(c["dados"], ensure_ascii=False)
        e = existentes.get(chave)
        if e is None:
            conn.execute(
                "INSERT INTO fito_alerta (site_name, doenca_en, regra_codigo, data, data_ultima, gravidade, tecnico,"
                " mensagem, nivel, nivel_max, dados, estado, condicao, aberto_em, atualizado_em)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberto', 1, ?, ?)",
                (*chave, dia, dia, c["gravidade"], c["tecnico"], c["mensagem"], c["nivel"], c["nivel"], dados,
                 agora, agora))
            novos += 1
            continue
        estado, reaberto = e["estado"], e["reaberto"]
        if e["condicao"] == 0 and (e["resolvido_por"] or "").startswith("sistema"):
            estado = (e["resolvido_por"].split(":", 1)[1:] or ["aberto"])[0]
        if estado != "aberto" and c["nivel"] > (e["nivel_visto"] if e["nivel_visto"] is not None else e["nivel_max"]):
            estado, reaberto = "aberto", 1
        conn.execute(
            "UPDATE fito_alerta SET data_ultima = ?, gravidade = ?, mensagem = ?, nivel = ?, nivel_max = ?, dados = ?,"
            " estado = ?, reaberto = ?, condicao = 1, fim_condicao = NULL, atualizado_em = ?,"
            " resolvido_em = CASE WHEN ? = 'resolvido' THEN resolvido_em END,"
            " resolvido_por = CASE WHEN ? = 'resolvido' THEN resolvido_por END WHERE id = ?",
            (dia, c["gravidade"], c["mensagem"], c["nivel"], max(c["nivel"], e["nivel_max"] or 0), dados, estado,
             reaberto, agora, estado, estado, e["id"]))
    for chave, e in existentes.items():
        if chave in vistos or e["condicao"] == 0:
            continue
        if e["data"] == dia:
            conn.execute("DELETE FROM fito_alerta WHERE id = ?", (e["id"],))
            continue
        if e["estado"] == "resolvido":
            conn.execute("UPDATE fito_alerta SET condicao = 0, fim_condicao = ?, atualizado_em = ? WHERE id = ?",
                         (dia, agora, e["id"]))
        else:
            conn.execute(
                "UPDATE fito_alerta SET condicao = 0, fim_condicao = ?, estado = 'resolvido', resolvido_em = ?,"
                " resolvido_por = ?, atualizado_em = ? WHERE id = ?",
                (dia, dia, f"sistema:{e['estado']}", agora, e["id"]))
            resolvidos += 1
    conn.commit()
    conn.close()
    return novos, resolvidos


def fito_alertas(desde=None, site_name=None):
    sql, args = "SELECT * FROM fito_alerta WHERE 1 = 1", []
    if desde:
        sql += " AND (data_ultima >= ? OR estado != 'resolvido')"
        args.append(desde)
    if site_name:
        sql += " AND site_name = ?"
        args.append(site_name)
    conn = get_db()
    rows = conn.execute(sql + " ORDER BY data_ultima DESC, id DESC", args).fetchall()
    conn.close()
    resultado = []
    for r in rows:
        d = dict(r)
        try:
            d["dados"] = json.loads(d["dados"] or "{}")
        except ValueError:
            d["dados"] = {}
        resultado.append(d)
    return resultado


def fito_alerta(alerta_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM fito_alerta WHERE id = ?", (alerta_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def fito_marcar_alerta(alerta_id, estado, por=None):
    """Marca visto / resolvido (na mao) / aberto. Guarda o nivel de agora: so' piorar dali reabre."""
    agora = _agora_cuiaba()
    conn = get_db()
    if estado == "visto":
        conn.execute("UPDATE fito_alerta SET estado = 'visto', visto_em = ?, visto_por = ?, nivel_visto = nivel_max,"
                     " reaberto = 0, atualizado_em = ? WHERE id = ?", (agora, por, agora, alerta_id))
    elif estado == "resolvido":
        conn.execute("UPDATE fito_alerta SET estado = 'resolvido', resolvido_em = ?, resolvido_por = ?,"
                     " nivel_visto = nivel_max, reaberto = 0, atualizado_em = ? WHERE id = ?",
                     (agora[:10], por, agora, alerta_id))
    else:
        conn.execute("UPDATE fito_alerta SET estado = 'aberto', atualizado_em = ? WHERE id = ?", (agora, alerta_id))
    conn.commit()
    conn.close()


def fito_alertas_abertos_por_fazenda():
    conn = get_db()
    rows = conn.execute("SELECT site_name, COUNT(*) AS n FROM fito_alerta WHERE estado = 'aberto' GROUP BY site_name")
    resultado = {r["site_name"]: r["n"] for r in rows}
    conn.close()
    return resultado

