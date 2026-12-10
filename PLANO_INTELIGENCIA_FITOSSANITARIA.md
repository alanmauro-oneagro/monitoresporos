# Plano técnico — Inteligência Fitossanitária OneAgro

> Documento de análise e proposta. **Nenhum código, tabela ou dado foi alterado.**
> Data da análise: 09/12/2026, branch `main`.
> **Andamento:** E1 (fundação), E2 (pressão de inóculo), E3 (eventos + IIH) e E4 (IRF + previsão de 5 dias) aprovadas e entregues em 09-10/12/2026; em 10/12/2026 o motor passou a cobrir **todas as doenças do Brasil** de Doenças e Culturas (pedido do Alan), com busca dos dados faltantes, germinação sem cópia, clima histórico desde 10/2025, registro de campo e análises; E5 (aplicações + proteção) e E6 (alertas, só na tela do Master) entregues em 10/12/2026 — ver a seção 6.
> As afirmações sobre o sistema atual vêm do código e dos arquivos do repositório. O que não pôde ser confirmado está marcado como **⚠ PENDÊNCIA**.

---

## Sumário

1. Diagnóstico da arquitetura atual
2. Funcionalidades reaproveitáveis
3. Arquitetura recomendada (componentes)
4. Modelo de dados
5. Fluxo de processamento
6. Plano de implementação em etapas
7. Pontos críticos e pendências
8. Estimativa de complexidade e dependências

---

## 1. Diagnóstico da arquitetura atual

### 1.1 Tecnologias

| Camada | Tecnologia (confirmada) | Onde |
|---|---|---|
| Backend | Python 3 + Flask 3.0.3, Flask-Login, Flask-Compress | `webapp/app.py` (~10,5 mil linhas) |
| Templates/Frontend | Jinja2 + Bootstrap + JavaScript puro; Leaflet 1.9.4 (mapas), Chart.js (gráficos), Turf 6.5 (geometria no navegador) | `webapp/templates/` (54 telas), `webapp/static/` |
| Banco | SQLite em modo WAL; ~52 tabelas; todas as consultas em `webapp/models.py` (~5,2 mil linhas) | `models.get_db()`, `init_db()` |
| Arquivos de dados | CSV/JSON no disco do servidor | `data/spore_counts.csv`, `data/sites.csv`, `data/open_meteo_diario.json`, `data/catalogos_estacoes/` |
| PDF / Excel | reportlab / openpyxl | `export_pdf.py`, `export_excel.py` |
| Geometria | shapely, pyshp | NDVI/CAR, sinal de celular |
| Servidor | gunicorn, 1 processo × 4 threads (`Procfile`) | Railway (`main` = produção, `qap` = teste) |
| App móvel | Capacitor abrindo `/app` | `mobile/` |
| Tarefas de fundo | Threads dentro do próprio processo web (`_whatsapp_scheduler_loop`, a cada 60 s) | `app.py` |

### 1.2 Estrutura de pastas e módulos

```
monitoresporos/
├── data/                       CSVs/JSON (BioScout + cache de clima)
├── webapp/
│   ├── app.py                  rotas, regras de negócio, cálculo de risco, relatórios (texto)
│   ├── models.py               todas as tabelas e consultas SQLite
│   ├── bioscout_fetch.py       busca na API BioScout -> spore_counts.csv / sites.csv
│   ├── data_reader.py          leitura dos CSV, status Normal/Atenção/Perigo, histórico
│   ├── weather_forecast.py     Open-Meteo (horário + diário + média de 3 modelos), MET Norway, cota
│   ├── inmet_stations.py, smn_stations.py, senamhi*, inumet, dmh_paraguay, dmc_stations
│   │                           estações oficiais por país (countries.py escolhe o provedor)
│   ├── virtual_farms.py        fazenda estimada por IDW (esporos interpolados)
│   ├── fungicida_data.py, agrofit_dados.py, adapar.py   base de fungicidas (Agrofit/ADAPAR)
│   ├── protocolo_manejo.py     guia de manejo (sintomas/objetivo/fonte por doença)
│   ├── export_pdf.py, export_excel.py, google_drive.py
│   ├── ndvi_service.py, soil*_service.py, sinal_celular.py, asaas.py, cotacao.py ...
│   ├── templates/, static/, whatsapp-bridge/ (Node, hoje só recuperação de senha)
│   └── tests/                  9 arquivos unittest (test_telas abre toda tela com 4 perfis)
├── mobile/                     app Capacitor
├── loadtest/                   Locust
└── *.ps1, BioScoutDashboard.xlsx   scripts/planilha legados (Windows)
```

### 1.3 Banco de dados — tabelas relevantes para o projeto

| Tabela | Conteúdo | Observação para o projeto |
|---|---|---|
| `sites` | `site_name` (único), `ativo` | Chave de tudo é o **nome** da fazenda (texto), não um id. Fazenda real vem do `sites.csv`; nunca é removida. |
| `virtual_farms` | fazendas estimadas / pontos só clima: lat, lon, `raio_km`, `tipo` | Renomear muda o `site_name` em cascata. |
| `disease_translations` | doença (chave `display_name_en`), nome PT, nome científico, `germ_temp_min/max`, `germ_ur_min`, `germ_molhamento_horas`, `germ_agua_livre_inibe`, `nome_editado`, `criado_em` | Já é um **cadastro de parâmetros por doença** (embrião do "modelo de doença"). |
| `doenca_cultura`, `doenca_pais`, setting `doenca_estados` | onde cada doença vale | Reaproveitar para escopo do modelo. |
| `farm_culturas` | cultura por fazenda e safra (`safra1/2/3`) | |
| `farm_plantio` | `data_plantio` (TEXTO), `talhao`, `variedade`, `ciclo_dias` (TEXTO) | Data em texto livre. |
| `farm_aplicacoes` | `data_aplicacao` (TEXTO: "25DAP" ou data), `talhao`, `fungicidas_quimicos`, `fungicidas_biologicos` (texto livre, várias linhas) | **Não é estruturado o bastante** para calcular proteção (ver 7.2). |
| `farm_produtos` | produtos por momento TS/Sulco/Folha em caixas (`caixa`, `talhao`, data em texto) | Idem. |
| `recommendation_notes`, `fungicida_nota_doenca` | "Sugestão OneAgro" por fazenda/doença e padrão | |
| `fungicida_monitoramento`, `fungicida_importado_item`, `fungicida_overrides` | guia de manejo e lista de fungicidas por doença | |
| `weather_station_overrides`, `site_country_overrides` | estação de clima escolhida / país da fazenda | Define de onde vem o clima de cada fazenda. |
| `cliente_pontos`, `fazendas_dados`, `planos`, `assinaturas`, `planos_fazenda` | clientes, fazendas do app, planos | Plano decide o que cada um vê (`RECURSOS_PLANO`). |
| `app_settings` | configurações em JSON (`regras_nivel_acao`, `tabela_precificacao`...) | |

Não há tabela de leituras de esporos nem de clima: ficam em arquivo (ver 1.4 e 1.5).

### 1.4 Como os dados do BioScout chegam

- `bioscout_fetch.fetch_recent` faz login em `https://rest.bioscout.com.au/api/Auth/login`, lista fazendas (`/api/Site/get`) e busca contagens (`/api/service-subscriptions/counts?From&To&SiteIds`).
- Janela de 30 dias (`LOOKBACK_DAYS`). Fazenda sem histórico completo busca desde 01/10/2025 (`FULL_HISTORY_SINCE`).
- As linhas são juntadas no `data/spore_counts.csv` pela chave (`tapeScanId`, `particulateId`). O merge só acrescenta ou atualiza, nunca apaga.
- Disparo (confirmado no código): **só** pelo botão "🔄 Atualizar" do Alertas ou pela auto-atualização quando alguém abre uma das 3 telas que chamam `_maybe_auto_refresh`.
  - O agendador (`_whatsapp_scheduler_loop`) cuida de NDVI, Agrofit, Anatel, backup e Drive, mas **não** busca o BioScout.
  - Se ninguém acessar o site, os esporos não se atualizam. Para o motor diário isso precisa mudar (ver 7.6, risco 9).
- Colunas do CSV: `siteName`, `deviceId`, `latitude`/`longitude`, `displayName`, `scientificName`, `warningConcentrationThreshold`, `dangerConcentrationThreshold`, `maximumConcentrationThreshold`, `samplingStartTime`, `samplingEndTime`, `count`, `concentration`.
- **Mancha-alvo na cópia local:** `displayName="Target Spot"`, `scientificName="Corynespora spp."`, limiares **Atenção 50 / Perigo 200**.
  - 2.128 leituras em 8 fazendas, de 02/10/2025 a 23/08/2026. A cópia local está desatualizada; a produção tem mais.
  - A amostragem observada é diária, de 10:00 a 16:00 UTC (06:00–12:00 em Cuiabá).
  - **⚠ PENDÊNCIA:** confirmar com a BioScout a unidade de `concentration` (o site exibe "esporos/m³"), a janela de amostragem de cada aparelho e se a fita pega só esse período ou é representativa do dia.
- `data_reader.compute_status` classifica cada leitura: abaixo de Atenção = Normal; ≥ Atenção = Atenção; ≥ Perigo = Perigo. Os limiares vêm do próprio BioScout.
- Fusão de doenças, apelidos e grafias: `data_reader.definir_apelidos` / `definir_grafias_preferidas`.
- Corte por usuário ("Ver dados a partir de"): `data_reader.corte_leituras`.
- **Clima do BioScout não é usado:** é dado de modelo, não sensor (memória `.claude/memory/oneagro_clima_bioscout_modelo.md`), e o endpoint responde 404. O `data/weather.csv` antigo não é lido.
- **Spray logs:**
  - A API do BioScout tem registros de pulverização ("spraylogs"), que o script legado `Fetch-BioScoutData.ps1` baixava para `spray_logs.csv`. O `bioscout_fetch.py` do site não os busca.
  - **⚠ PENDÊNCIA:** verificar se as fazendas registram aplicações no BioScout e qual o formato. Pode ser uma fonte automática de aplicações.

### 1.5 Integração climática

- **Fonte principal:** Open-Meteo, por coordenada da "estação de referência" da fazenda (`_weather_coords_all`). Opções por fazenda: a própria coordenada, uma das 3 estações oficiais mais próximas ou a média das 3.
  - Horário: `temperature_2m`, `relative_humidity_2m`, `precipitation`, `wind_direction_10m` (`_HOURLY_CAMPOS`).
  - Diário: chuva, temperatura máxima/mínima, nuvens, probabilidade de chuva, vento dominante e máximo.
  - Previsão de 7 dias; o site usa 5 (`previsao_5_dias`) mais a previsão horária por dia (`previsao_horaria_por_dia`).
  - Chuva prevista = média de 3 modelos (ECMWF IFS 0,25, GFS, ICON).
- **Histórico horário:**
  - Fica guardado em `data/open_meteo_diario.json` por ponto, até **400 dias** (`DIAS_HISTORICO_GUARDADOS`).
  - A 1ª busca de um ponto traz 92 dias passados; as seguintes, 3 dias.
  - Leituras 3×/dia (04:45, 11:45, 17:45), mais o "Atualizar" das últimas 24 h.
- **Estações oficiais** (INMET/SMN/SENAMHI/INUMET/DMH/DMC), conforme o país: quando existem, têm prioridade no horário medido (`_completar_clima_horario`, `horas_estacao_por_dia`).
- **Reserva:** MET Norway quando a Open-Meteo falha ou estoura a cota. A cota diária é controlada (`_abrir_json`, limites de 7.000 para grades e 9.500 no total por dia).
- **Não existem hoje:** molhamento foliar medido, ponto de orvalho, radiação, umidade do solo. O molhamento é **inferido** (UR ≥ limiar ou chuva > 0,2 mm).

### 1.6 Como os indicadores de risco são calculados e exibidos hoje

| Indicador | Função | Regra atual |
|---|---|---|
| Status de esporos (Normal/Atenção/Perigo) | `data_reader.compute_status` | Última leitura × limiares do BioScout |
| Risco de infecção "agora" (verde/amarelo/vermelho) | `app._calc_risco_germinacao` | Conta, nas **últimas 24 h**, as horas com temperatura entre `germ_temp_min` e `germ_temp_max` **e** (UR ≥ `germ_ur_min` **ou** chuva > 0,2 mm). O inverso vale quando a água livre inibe. ≥ limiar de molhamento = vermelho; ≥ metade = amarelo. |
| Risco diário % (histórico e gráficos) | `app.calc_risco_diario_pct` | Mesma regra, por dia: horas favoráveis ÷ horas de molhamento × 100 (máximo 100) |
| Previsão de risco 5 dias | `app._calc_previsao_risco_germinacao` | Mesma regra sobre a previsão horária: 100% = Alto, 50% = Médio |
| Nível de ação (Preparar aplicação / Acompanhar / Monitorar) | `app._nivel_acao`, regras editáveis `regras_nivel_acao` | Concentração (Perigo/Atenção/Normal/sem leitura) × nº de dias de risco alto nos 5 previstos (padrão 3) |
| Favorabilidade climática (sem esporos) | `_favorabilidade_ponto`, `_riscos_climaticos_*` | Risco de germinação das doenças com parâmetros, do país e cultura da fazenda |
| Fazenda estimada | `virtual_farms.interpolar_cards` / `interpolar_serie_diaria` | IDW das fazendas reais dentro do raio |

- **Parâmetros atuais da mancha-alvo:**
  - Em `_PESQUISA_GERMINACAO` (`app.py`): `corynespora` = 25–30 °C, UR ≥ 90%, **12 h** de molhamento.
  - Aplicados em `disease_translations` pela aba Doenças e Culturas.
  - **⚠ PENDÊNCIA:** origem bibliográfica exata desses números (ver 7.4).
- **Onde aparecem:** Alertas (`dashboard.html`), Recomendações, Gráficos (site e app), relatório em texto, PDF e Google Drive.

### 1.7 Como os relatórios são gerados

- **Texto:** `_preparar_relatorio(site, safra)` monta os dados (cards, clima, previsão, nível de ação, guia, produtos) e `_format_whatsapp_message` gera o texto. Vale para a aba Relatórios do app e o TXT do Drive.
- **PDF:** `export_pdf.build_recommendation_pdf`, modelo "Monitoramento e Manejo": resumo da semana, clima, rosa dos ventos e croqui de aplicação, "Entrar com aplicação", "Acompanhar", "Monitorar" e plano de acompanhamento.
- **Entrega:**
  - O envio por WhatsApp de relatórios **foi retirado**; hoje o canal de recuperação de senha é o único que usa WhatsApp.
  - Todo dia, a partir da hora configurada, `_enviar_relatorios_google_drive` grava TXT/PDF/NDVI no Google Drive conforme o plano da fazenda.
- **Excel:** `export_excel.py` (Gerenciar Exportações).
- Não existe hoje um relatório **semanal** consolidado nem histórico de relatórios gerados (só arquivos no Drive).

### 1.8 Limitações estruturais que afetam o projeto

1. Chave de fazenda = nome em texto (renomear propaga em cascata).
2. Leituras e clima em arquivos CSV/JSON, sem índice nem consulta por período. Cada tela relê o CSV, mitigado por cache em memória.
3. Datas de plantio e aplicação em **texto livre** ("25DAP", "17/11/2026"), sem produto vinculado a cadastro nem período residual.
4. Agendador numa thread do processo web: processamento pesado concorre com as telas.
5. Migração de escala já planejada (CLAUDE.md, Fases 1 a 7: Postgres, worker separado...). O projeto novo deve nascer compatível com ela.

---

## 2. Funcionalidades reaproveitáveis (não substituir)

| Já existe | Reaproveitar como |
|---|---|
| `bioscout_fetch` + `spore_counts.csv` + `data_reader` (status, apelidos, fusões, corte por usuário) | Fonte de **inóculo**; nada muda na busca |
| `disease_translations` (germinação por doença) + `_PESQUISA_GERMINACAO` | Parâmetros iniciais do **modelo de doença**; continuam valendo para as telas atuais |
| `doenca_cultura`, `doenca_pais`, `doenca_estados` | Escopo do modelo (em que cultura/país/estado ele roda) |
| `weather_forecast` (histórico horário de 400 dias, previsão horária de 7 dias, média de 3 modelos, cota, reserva MET Norway) + estações oficiais | **Única** fonte climática do motor; sem nova chamada externa na 1ª fase |
| `calc_risco_diario_pct` / `_calc_previsao_risco_germinacao` | Base da conta de "hora favorável". O motor novo usa a mesma regra no início, para ficar coerente com o que o cliente já vê. |
| `_nivel_acao` + `regras_nivel_acao` | Continua como está. O motor novo **acrescenta** índices; depois de validado, pode alimentar a matriz. |
| `virtual_farms` (IDW) | Inóculo estimado para fazendas sem estação |
| `farm_culturas`, `farm_plantio`, `farm_aplicacoes`, `farm_produtos`, catálogo de produtos, base Agrofit/ADAPAR | Base do **registro de aplicações**. As telas atuais continuam; a parte estruturada entra ao lado. |
| `_preparar_relatorio`, `export_pdf`, Google Drive por plano | Infraestrutura do **relatório semanal** (nova seção ou novo documento) |
| Planos (`RECURSOS_PLANO`), `@master_required`, `@aba_required` | Liberação comercial dos módulos novos |
| `app_settings` (JSON) | Ajustes globais pequenos (ex.: liga/desliga do motor) |
| Testes `test_telas` (toda tela com 4 perfis) | Rede de segurança: telas novas entram sozinhas |

---

## 3. Arquitetura recomendada

### 3.1 Princípios

1. **Aditiva:**
   - Tabelas e módulos novos, sem mudar colunas existentes.
   - O cálculo atual (`_calc_risco_germinacao`, `_nivel_acao`) segue intacto até o novo ser validado.
2. **Modelo de doença como dado, não como código:**
   - Cada doença tem um registro com parâmetros versionados.
   - O motor é genérico; mancha-alvo é o 1º registro.
   - Uma 2ª doença = novo registro + validação, sem reescrever o motor.
3. **Processamento diário materializado:**
   - Cálculos guardados em tabelas por fazenda × doença × dia.
   - As telas leem resultados prontos, não recalculam a cada acesso.
4. **Modo sombra antes de exibir:** o motor roda e grava, mas só o Master vê, até a validação agronômica.
5. **Compatível com a migração de escala:**
   - SQL simples, datas ISO, chave técnica além do nome.
   - Pronto para ir ao Postgres e ao worker (Fases 1 e 2) sem redesenho.
6. **Rastreabilidade:** todo índice gravado guarda a versão do modelo e a fonte de clima usada.

### 3.2 Módulos novos (pacote proposto `webapp/inteligencia/`)

| Módulo | Responsabilidade |
|---|---|
| `modelos.py` | Carrega o registro do modelo de doença (parâmetros, pesos, faixas, versão) |
| `clima_diario.py` | Consolida, por ponto de clima e dia, as horas e agregados (horas favoráveis por modelo, horas de UR ≥ X, chuva, temperatura média, origem medida/prevista). Usa `weather_forecast` e estações oficiais. |
| `inoculo.py` | Pressão de inóculo diária por fazenda/doença: última leitura, média móvel, tendência, normalização pelos limiares, estimado por IDW |
| `eventos.py` | Detecta **eventos favoráveis à infecção** (período contínuo de condição favorável ≥ duração mínima) e grava o histórico |
| `indices.py` | Calcula IIH e IRF (fórmulas em 3.4 e 3.5) |
| `protecao.py` | Estado de proteção da lavoura a partir das aplicações estruturadas (período residual, lavagem por chuva) |
| `alertas.py` | Regras de alerta inteligente, deduplicação, gravidade, destinatários |
| `relatorio_semanal.py` | Monta o relatório semanal (dados + PDF/texto) com a infraestrutura atual |
| `processamento.py` | Orquestra o job diário (e o reprocessamento de período) |

### 3.3 Componentes

**a) Motor de inteligência epidemiológica**

Processa, para cada fazenda ativa × doença com modelo ativo:

```
clima_diario → eventos → pressão de inóculo → proteção → IIH → IRF → alertas
```

Roda 1×/dia depois da leitura de clima das 04:45 e da busca BioScout, e sob demanda ("Reprocessar", Master).

**b) Monitoramento da pressão de inóculo**
- Entrada: leituras do `spore_counts.csv` da doença (pela chave em inglês, respeitando fusões) ou IDW para fazenda estimada.
- Saída diária:
  - concentração do dia (máxima e média, se houver mais de uma leitura);
  - média móvel de 3 e 7 dias;
  - **índice de pressão 0–1**: concentração ÷ limiar de Perigo, com teto;
  - tendência (subindo/estável/caindo, pela inclinação dos últimos 7 dias);
  - dias sem leitura (qualidade do dado).

**c) Histórico de eventos favoráveis à infecção**
- Evento = sequência contínua de horas favoráveis (temperatura na faixa e molhamento inferido) com duração ≥ `molhamento_min_h` do modelo.
  - Interrupções curtas, até `tolerancia_interrupcao_h`, não quebram o evento.
- Gravar: início, fim, duração, temperatura média, UR média, chuva, severidade (duração ÷ mínimo, temperatura em relação ao ótimo) e origem do clima (medido/modelo/previsto).
- Diferença para hoje: o cálculo atual conta horas **soltas** nas 24 h; evento exige **continuidade**, que é o mais aceito para molhamento.
  - **⚠ PENDÊNCIA científica** (7.4).

**d) Índice de Infecção Histórica (IIH)**

Mede o quanto de infecção provável já ocorreu nos últimos N dias (padrão proposto: 14, dentro do período latente da doença):

```
IIH = Σ (dias d na janela) [ severidade_evento(d) × pressão_inóculo(d) × (1 − proteção(d)) × peso_tempo(d) ]
      normalizado para 0–100
```

- `peso_tempo`: dias mais recentes pesam mais (decaimento configurável no modelo).
- Leitura agronômica: "infecções que podem estar latentes e aparecer nos próximos dias". Serve para orientar a vistoria a campo.

**e) Índice de Risco Futuro (IRF)**

Risco de novas infecções nos próximos 5 dias:

```
IRF = máx/combinação (dias d+1..d+5) [ favorabilidade_prevista(d) × pressão_inóculo_atual × (1 − proteção_prevista(d)) × confiança(d) ]
      normalizado para 0–100, com faixas Baixo/Médio/Alto/Muito alto
```

- `favorabilidade_prevista`: eventos previstos pela previsão horária (mesma detecção do item c).
- `confiança`: cai com a distância do dia (d+1 > d+5) e com a probabilidade de chuva.
- `proteção_prevista`: considera o fim do período residual das aplicações.

**f) Previsão de 5 dias**
- Reaproveita `previsao_5_dias` e `previsao_horaria_por_dia`.
- Saída por dia: favorabilidade (0–100), eventos previstos, chuva/probabilidade, se a lavoura estará protegida e o IRF do dia.
- Gravada a cada rodada (`previsao_risco_diaria`) para **comparar previsto × ocorrido** (validação do modelo).

**g) Registro e histórico de aplicações de fungicidas**
- Tabela nova estruturada: data **real** (ISO), fazenda, talhão, safra, produto (do catálogo), ingredientes/grupo de ação (FRAC), tipo químico/biológico, dose, volume e origem (digitada, importada do texto atual, spray log BioScout).
- **Convivência com o atual:**
  - As telas de Manejos continuam gravando `farm_aplicacoes` e `farm_produtos`.
  - Uma rotina de conversão tenta transformar as linhas antigas: "17/11/2026" vira data; "25DAP" + `farm_plantio.data_plantio` vira data.
  - O que não converter fica marcado "não estruturado" para o usuário completar.
  - **⚠ PENDÊNCIA:** decidir se a tela de Aplicações passa a gravar nos dois lugares ou se a nova substitui (decisão de produto).

**h) Monitoramento da proteção da cultura**
- Para cada aplicação: período residual do produto (parâmetro por produto/grupo; padrão por modelo de doença) e redução por chuva acumulada após a aplicação (lavagem).
- Saída diária: `proteção` 0–1, dias restantes e "janela de reaplicação".
- **⚠ PENDÊNCIA científica:** residual por produto/ativo e limiar de lavagem (7.4).

**i) Alertas inteligentes**

Regras sobre os índices, configuráveis por modelo de doença:
- IRF alto e lavoura sem proteção nos próximos dias → "Preparar aplicação".
- Evento favorável longo ocorrido e IIH acima do limiar → "Vistoriar: possível infecção latente".
- Pressão de inóculo em alta por 3 dias seguidos → "Inóculo crescente".
- Proteção terminando com previsão favorável → "Proteção acaba em X dias".
- Falta de dado (sem leitura há N dias, clima de reserva) → alerta técnico só para a equipe.

Funcionamento:
- Deduplicação: o mesmo alerta não repete enquanto a condição continuar; reabre se piorar.
- Estados: aberto, visto, resolvido.
- Canal na 1ª fase: telas (Alertas/Recomendações) e relatório. Envio externo (e-mail, Drive, WhatsApp) depois, conforme decisão comercial, já que o WhatsApp de relatórios foi desligado.

**j) Relatório semanal de inteligência fitossanitária**
- Por fazenda (e agrupado por grupo econômico, como já existe), gerado 1×/semana em dia configurável.
- Conteúdo:
  - pressão de inóculo da semana (gráfico);
  - eventos favoráveis ocorridos;
  - IIH e evolução;
  - IRF dos próximos 5 dias;
  - status de proteção e aplicações da semana;
  - alertas da semana;
  - recomendação (guia de manejo e Sugestão OneAgro).
- Saída: PDF e texto pela mesma infraestrutura (`export_pdf`, Drive). Fica gravado em `relatorio_semanal` para histórico e reenvio.

### 3.4 Diagrama de operação

```mermaid
flowchart LR
  subgraph Fontes
    B[API BioScout<br/>contagem de esporos]
    OM[Open-Meteo<br/>horário + previsão 7d]
    EO[Estações oficiais<br/>INMET/SMN/...]
    U[Usuário<br/>Manejos: plantio,<br/>aplicações]
    SL[Spray logs BioScout<br/>⚠ a confirmar]
  end
  subgraph Existente
    BF[bioscout_fetch] --> SC[(spore_counts.csv)]
    WF[weather_forecast] --> OMJ[(open_meteo_diario.json)]
    DB[(SQLite: fazendas, doenças,<br/>culturas, aplicações texto)]
  end
  B --> BF
  OM --> WF
  EO --> WF
  U --> DB
  SL -.-> AP
  subgraph Motor[Motor de inteligência - novo]
    MD[Modelo de doença<br/>parâmetros versionados]
    CD[Clima diário consolidado]
    EV[Eventos favoráveis]
    IN[Pressão de inóculo]
    AP[Aplicações estruturadas]
    PR[Proteção da cultura]
    IIH[IIH]
    IRF[IRF + previsão 5 dias]
    AL[Alertas]
    RS[Relatório semanal]
  end
  OMJ --> CD
  SC --> IN
  DB --> AP
  MD --> EV & IN & PR & IIH & IRF & AL
  CD --> EV
  EV --> IIH
  IN --> IIH & IRF
  AP --> PR
  PR --> IIH & IRF
  CD --> IRF
  IIH & IRF & PR & IN --> AL
  IIH & IRF & AL & PR & IN & EV --> RS
  subgraph Saídas[Saídas - reaproveitadas]
    T[Telas: Alertas, Recomendações,<br/>Gráficos, app]
    PDF[PDF/TXT + Google Drive]
  end
  AL --> T
  IIH & IRF --> T
  RS --> PDF
```

---

## 4. Modelo de dados proposto

Convenções:
- Tabelas novas com prefixo `fito_`.
- Datas ISO (`AAAA-MM-DD` / `AAAA-MM-DDTHH:MM`), hora de Cuiabá via `_agora_cuiaba()` em `criado_em`.
- Fazenda referenciada por `site_name`, igual ao resto do banco, **e incluída na cascata de renomear** (`_VIRTUAL_FARM_RENAME_TABLES`).
- Doença referenciada pela chave em inglês `doenca_en`, igual a `disease_translations`, e incluída nas cascatas de renomear/fundir.

**⚠ PENDÊNCIA de arquitetura:** a chave por nome é frágil. Recomendo introduzir `sites.id` como referência nas tabelas novas na Fase 1 (Postgres). Até lá, seguir o padrão atual para não criar dois mundos.

### 4.1 Entidades e relações

```mermaid
erDiagram
  sites ||--o{ fito_inoculo_diario : tem
  sites ||--o{ fito_evento_infeccao : tem
  sites ||--o{ fito_indice_diario : tem
  sites ||--o{ fito_aplicacao : recebe
  sites ||--o{ fito_alerta : gera
  sites ||--o{ fito_relatorio_semanal : gera
  disease_translations ||--o{ fito_modelo_doenca : "parametriza"
  fito_modelo_doenca ||--o{ fito_evento_infeccao : detecta
  fito_modelo_doenca ||--o{ fito_indice_diario : calcula
  fito_ponto_clima ||--o{ fito_clima_diario : agrega
  sites }o--|| fito_ponto_clima : "usa clima de"
  fito_aplicacao ||--o{ fito_aplicacao_produto : contém
  catalogo_produtos ||--o{ fito_aplicacao_produto : referencia
  fito_produto_residual ||--o{ fito_aplicacao_produto : define
  fito_indice_diario ||--o{ fito_previsao_diaria : projeta
  fito_alerta }o--|| fito_regra_alerta : "segue"
```

### 4.2 Tabelas

**`fito_modelo_doenca`**: o "modelo" de cada doença. Versionado: nova versão = nova linha; a antiga fica para auditoria.

| Campo | Tipo | Descrição |
|---|---|---|
| id | INTEGER PK | |
| doenca_en | TEXT | chave de `disease_translations` (ex.: "Target Spot") |
| versao | INTEGER | 1, 2, 3... |
| ativo | INTEGER | só uma versão ativa por doença |
| modo | TEXT | `sombra` (só Master vê) / `publicado` |
| culturas | TEXT (JSON) | ex.: ["Soja"]; vazio = usa `doenca_cultura` |
| temp_min, temp_otima_min, temp_otima_max, temp_max | REAL | faixa e ótimo (°C) |
| ur_min | REAL | UR para contar molhamento |
| chuva_molha_mm | REAL | chuva/hora que conta como molhamento (hoje 0,2) |
| molhamento_min_h | REAL | duração mínima do evento |
| tolerancia_interrupcao_h | REAL | interrupção que não quebra o evento |
| agua_livre_inibe | INTEGER | como o atual |
| janela_iih_dias | INTEGER | ex.: 14 |
| decaimento_iih | REAL | peso por dia |
| residual_padrao_dias | REAL | quando o produto não tem residual próprio |
| chuva_lavagem_mm | REAL | chuva após aplicação que reduz proteção |
| faixas_irf / faixas_iih | TEXT (JSON) | cortes Baixo/Médio/Alto/Muito alto |
| pesos | TEXT (JSON) | pesos das fórmulas |
| fonte_cientifica | TEXT | referências usadas |
| criado_em, criado_por, observacao | TEXT | |

Parâmetros iniciais da mancha-alvo:
- Faixa e molhamento: os do `_PESQUISA_GERMINACAO` (25–30 °C, UR 90%, 12 h).
- Demais campos: **a definir com validação agronômica**.
- O modelo nasce em `sombra`.

**`fito_ponto_clima`**: cada coordenada/estação de clima usada (a mesma de `_weather_coords_all`).

| Campo | Tipo |
|---|---|
| chave | TEXT PK ("lat,lon" ou "pais:codigo") |
| tipo | TEXT (`open_meteo`, `estacao_oficial`, `media_3`) |
| lat, lon | REAL |

**`fito_clima_diario`**: agregado diário por ponto de clima. A hora a hora continua no JSON atual.

| Campo | Tipo | Descrição |
|---|---|---|
| ponto_chave, data | TEXT, PK composta | |
| origem | TEXT | `medido` / `modelo` / `previsto` (+ provedor) |
| temp_media, temp_min, temp_max | REAL | |
| ur_media, horas_ur90 | REAL | |
| chuva_mm | REAL | |
| horas_validas | INTEGER | qualidade (24 = completo) |
| atualizado_em | TEXT | |

**`fito_inoculo_diario`**

| Campo | Tipo | Descrição |
|---|---|---|
| site_name, doenca_en, data | PK composta | |
| concentracao | REAL | do dia (máx.) |
| media_3d, media_7d | REAL | |
| pressao | REAL | 0–1 (÷ limiar Perigo do BioScout) |
| tendencia | TEXT | subindo/estável/caindo |
| status_bioscout | TEXT | Normal/Atenção/Perigo (o mesmo de hoje) |
| origem | TEXT | `leitura` / `idw` / `sem_leitura` |
| dias_sem_leitura | INTEGER | |

**`fito_evento_infeccao`**

| Campo | Tipo |
|---|---|
| id | INTEGER PK |
| site_name, doenca_en, modelo_id | |
| inicio, fim | TEXT (data/hora) |
| duracao_h, temp_media, ur_media, chuva_mm | REAL |
| severidade | REAL (0–1+) |
| origem | `observado` / `previsto` |
| criado_em | TEXT |

**`fito_indice_diario`**: um registro por fazenda × doença × dia (o "painel" do motor).

| Campo | Tipo |
|---|---|
| site_name, doenca_en, data | PK composta |
| modelo_id | INTEGER |
| iih, iih_faixa | REAL, TEXT |
| irf, irf_faixa | REAL, TEXT |
| pressao_inoculo | REAL |
| protecao | REAL (0–1) |
| horas_favoraveis | REAL |
| qualidade | TEXT (JSON: clima medido/modelo, dias sem leitura...) |
| calculado_em | TEXT |

**`fito_previsao_diaria`**: o que foi previsto em cada rodada, para comparar com o ocorrido.

| Campo | Tipo |
|---|---|
| site_name, doenca_en, data_rodada, data_alvo | PK composta |
| favorabilidade, irf | REAL |
| chuva_mm, chuva_prob | REAL |
| protegido | INTEGER |

**`fito_aplicacao`** / **`fito_aplicacao_produto`**

| fito_aplicacao | Tipo |
|---|---|
| id | INTEGER PK |
| site_name, safra, talhao | TEXT |
| data | TEXT (ISO, obrigatório) |
| origem | `manejos` (convertida de `farm_aplicacoes`), `digitada`, `bioscout_spraylog` |
| origem_ref | TEXT (id da linha original) |
| estruturada | INTEGER (0 = data não convertida, precisa completar) |
| criado_em, criado_por | TEXT |

| fito_aplicacao_produto | Tipo |
|---|---|
| aplicacao_id | FK |
| produto_nome | TEXT |
| catalogo_id | FK `catalogo_produtos` (opcional) |
| ingredientes | TEXT |
| tipo | `quimico` / `biologico` |
| grupo_frac | TEXT |
| dose, unidade | REAL, TEXT |

**`fito_produto_residual`**: período residual por ingrediente/grupo (parâmetro agronômico).

| Campo | Tipo |
|---|---|
| chave | TEXT PK (ingrediente ou grupo FRAC) |
| residual_dias | REAL |
| fonte | TEXT |

**`fito_regra_alerta`** / **`fito_alerta`**

| fito_regra_alerta | |
|---|---|
| id, codigo (ex. `irf_alto_sem_protecao`), doenca_en (NULL = todas), condicao (JSON), gravidade, mensagem_modelo, ativo | |

| fito_alerta | |
|---|---|
| id, site_name, doenca_en, regra_id, data, gravidade, mensagem, dados (JSON) | |
| estado (`aberto`/`visto`/`resolvido`), aberto_em, atualizado_em, resolvido_em, visto_por | |

**`fito_relatorio_semanal`**

| Campo | Tipo |
|---|---|
| id | INTEGER PK |
| site_name (ou grupo) | TEXT |
| semana_inicio, semana_fim | TEXT |
| dados | TEXT (JSON com o que entrou) |
| pdf_drive_id / arquivo | TEXT |
| gerado_em | TEXT |

**`fito_processamento`**: log de cada execução do motor (início, fim, fazendas, erros, versão). Essencial para depurar.

### 4.3 Dados existentes reaproveitados sem cópia

- `spore_counts.csv` (via `data_reader`)
- `open_meteo_diario.json` / estações (via `weather_forecast`)
- `disease_translations`, `doenca_cultura`, `farm_culturas`, `farm_plantio`, `catalogo_produtos`, base Agrofit (ingredientes por produto)

Na Fase 1 (Postgres), as leituras de esporos e o clima horário viram tabelas (já previsto no plano de escala), e o motor passa a ler delas sem mudar a lógica.

---

## 5. Fluxo de processamento

```mermaid
sequenceDiagram
  participant AG as Agendador (thread hoje / worker na Fase 2)
  participant BS as bioscout_fetch
  participant WF as weather_forecast
  participant M as Motor (inteligencia/processamento.py)
  participant DB as Banco (tabelas fito_*)
  participant UI as Telas / Relatórios

  AG->>BS: busca esporos (janela 30 dias)
  AG->>WF: leitura de clima 04:45 (histórico + previsão)
  AG->>M: rodar diário (após as duas)
  M->>DB: lê modelos ativos, fazendas ativas, aplicações
  loop por fazenda × doença com modelo ativo
    M->>WF: horas observadas (janela IIH) + previsão horária 5 dias
    M->>DB: grava fito_clima_diario
    M->>DB: detecta e grava eventos (observados + previstos)
    M->>DB: grava inóculo do dia (leitura ou IDW)
    M->>DB: calcula proteção (aplicações + residual + chuva)
    M->>DB: grava IIH, IRF, previsão 5 dias
    M->>DB: avalia regras -> abre/atualiza/resolve alertas
  end
  M->>DB: log fito_processamento
  AG->>M: semanal (dia configurado): gera relatório
  M->>UI: PDF/TXT -> Google Drive (infra atual)
  UI->>DB: telas leem resultados prontos
```

Regras do fluxo:
- **Idempotente:** reprocessar o mesmo dia sobrescreve o resultado (chave fazenda × doença × data).
- **Reprocessamento de período** (Master): ao mudar parâmetros do modelo ou importar aplicações antigas. Grava com o novo `modelo_id`.
- **Isolado das telas:** se o motor falhar, as telas atuais seguem funcionando. O processamento grava erro no log e tenta de novo.
- **Custo de clima:** o motor **não** faz chamadas extras à Open-Meteo. Usa o que `weather_forecast` já guardou, respeitando a cota diária já existente.

---

## 6. Plano de implementação em etapas

Cada etapa vai para o QAP, é validada e só então vai para produção. Nenhuma etapa altera tabelas ou telas existentes, exceto onde indicado como "integração".

| # | Etapa | Entregáveis | Depende de | Critérios de validação |
|---|---|---|---|---|
| **E0** | Validação científica e decisões | Parâmetros da mancha-alvo assinados por agrônomo responsável (faixas, molhamento, residual, lavagem, pesos, faixas de IIH/IRF); respostas às pendências da seção 7; decisão sobre aplicações (7.2) | — | Documento de parâmetros aprovado pelo Alan e pelo responsável técnico |
| **E1** | Fundação | Busca BioScout agendada antes do job (hoje só acontece com acesso às telas); pacote `webapp/inteligencia/`, tabelas `fito_modelo_doenca`, `fito_processamento`, `fito_clima_diario`, `fito_ponto_clima`; cadastro do modelo da mancha-alvo em `sombra`; tela Master "Inteligência > Modelos" (`@master_required`); job diário (só clima diário) | E0 (parâmetros podem começar provisórios) | Testes unitários; `test_telas` verde; clima diário bate com o histórico horário do JSON (amostragem de fazendas) |
| **E2** | Pressão de inóculo | `fito_inoculo_diario` com histórico desde 10/2025; gráfico Master de pressão × tempo | E1 | Concentração diária confere com `spore_counts.csv`; status igual ao `compute_status` atual em 100% dos dias; IDW igual a `virtual_farms.interpolar_serie_diaria` |
| **E3** | Eventos + IIH | `fito_evento_infeccao`, `fito_indice_diario.iih`; tela Master por fazenda (linha do tempo de eventos + IIH) | E1, E2 | Detecção de eventos testada com séries sintéticas; comparação com `calc_risco_diario_pct` (dias de 100% devem ter evento, salvo diferença de continuidade explicada); revisão agronômica de 2–3 fazendas reais na safra passada |
| **E4** | IRF + previsão 5 dias | `fito_indice_diario.irf`, `fito_previsao_diaria`; quadro de 5 dias (Master) | E3 | Fórmula com testes; após 2–3 semanas em sombra, comparar IRF previsto × eventos que de fato ocorreram (acerto por faixa) |
| **E5** | Aplicações estruturadas + proteção | `fito_aplicacao(_produto)`, `fito_produto_residual`; conversão das linhas de `farm_aplicacoes` (relatório do que não converteu); campo de data real na tela de Aplicações (**integração**, conforme decisão de E0); proteção diária entrando no IIH/IRF | E0 (decisão), E3 | Conversão sem perda (as linhas originais intactas, contagem conferida); proteção calculada bate com casos de teste; telas de Manejos continuam iguais para quem não usa o novo campo |
| **E6** | Alertas inteligentes | `fito_regra_alerta`, `fito_alerta`; regras iniciais; lista de alertas (Master, depois equipe); deduplicação | E4, E5 | Nenhum alerta duplicado em 30 dias simulados; Alan revisa a lista de alertas gerados no período em sombra |
| **E7** | Relatório semanal | `fito_relatorio_semanal`; PDF/TXT no modelo atual; envio ao Drive pela regra do plano; recurso de plano novo (ex.: `inteligencia_fito`) | E4–E6 | Relatório de fazenda de teste aprovado pelo Alan; gerado no dia/hora corretos no QAP; nada muda nos relatórios diários atuais |
| **E8** | Publicação controlada | Modo `publicado` por modelo; índices nas telas do cliente (Recomendações/app) conforme plano; opcional: alimentar `_nivel_acao` | E7 + validação de campo | Aprovação explícita do Alan; período de sombra concluído com resultados documentados |
| **E9** | 2ª doença (prova de extensibilidade) | Novo registro em `fito_modelo_doenca` (sugestão: ferrugem-asiática, *Phakopsora*, já lida pelo BioScout) **sem mudar código do motor** | E8 | Ativada só com cadastro e validação; motor e telas sem alteração |

**E1 entregue (09/12/2026):**
- Pacote `webapp/inteligencia/` e as 5 tabelas `fito_*` (modelo, ponto de clima, ligação fazenda → ponto, clima diário, log).
- Mancha-alvo em modo sombra (versão 1) e tela Master "Inteligência Fitossanitária".
- Rodada diária às 5:00: busca o BioScout e depois monta o clima diário.
- Diferenças em relação ao desenho:
  - O clima diário guarda agregados neutros (temperatura, UR, horas com UR ≥ 90%, chuva). As horas favoráveis por modelo ficam para a E3, junto com os eventos.
  - A ligação fazenda → ponto ganhou a tabela `fito_site_clima`, com ponto principal e reserva.

**E2 entregue (09/12/2026):**
- Tabela `fito_inoculo_diario` e módulo `webapp/inteligencia/inoculo.py`, calculados na mesma rodada diária (depois do clima).
- Uma linha por fazenda, doença com modelo ativo e dia, de 01/10/2025 até hoje.
- Fazenda real: a leitura do dia do BioScout. Fazenda estimada: o IDW dia a dia da aba Gráficos.
- Tela Master: gráfico de pressão × tempo e tabela dos últimos 14 dias com a conferência "Confere".
- Diferenças em relação ao desenho:
  - A "concentração do dia" é a mesma leitura que o site já usa: a mais recente do dia, ou a maior quando uma veio de doença fundida. O desenho dizia "máximo do dia". A diferença só aparece nos poucos dias com duas leituras (17 de 2.107 na mancha-alvo).
  - Tendência = média de 3 dias comparada com a de 7 dias: 20% acima ou abaixo, e pelo menos 1 esporo/m³ de diferença.
  - Cada linha guarda também os limiares de Atenção e Perigo do dia.

**E3 entregue (09/12/2026):**
- Tabelas `fito_evento_infeccao` e `fito_indice_diario` (IIH) e módulos `eventos.py` e `indices.py`, calculados na mesma rodada diária (depois do inóculo).
- Evento = horas favoráveis **seguidas** (mesma regra de hora favorável de `calc_risco_diario_pct`, com os parâmetros do modelo), com pelo menos `molhamento_min_h`. Interrupção de até `tolerancia_interrupcao_h` não quebra o evento, e as horas da interrupção não contam na duração. Hora sem clima conta como interrupção.
- Eventos observados e previstos: evento que passa da hora atual é "previsto" e é refeito a cada rodada.
- Horas do ponto principal; as que faltam (previsão, quando o principal é estação) vêm da reserva.
- Severidade = duração ÷ mínimo × fator de temperatura (1 na faixa ótima, caindo até 0,5 na mínima/máxima; sem faixa ótima = 1), com teto de 3.
- IIH:
  - Soma, na janela do modelo (padrão 14 dias), de severidade dos eventos observados que terminaram no dia × pressão de inóculo × decaimento^dias (padrão 0,9).
  - 100 = 2 eventos completos com pressão 1 no dia (`pesos.iih_referencia`).
  - Dia sem leitura usa a última pressão dos 7 dias anteriores.
  - Faixas padrão 25/50/75 (Baixo/Médio/Alto/Muito alto).
  - Proteção = 0 até a E5.
  - Todos esses números são provisórios (P4).
- Tela Master:
  - coluna IIH na lista de fazendas;
  - gráfico de IIH × horas favoráveis (120 dias);
  - eventos dos últimos 30 dias e previstos;
  - tabela de 14 dias com a "Regra atual" (`calc_risco_diario_pct` nas mesmas horas) e o resumo "dias de 100% com evento / sem evento (horas não seguidas)" — é a comparação pedida no critério de aceite.
- Falta a revisão agronômica de 2–3 fazendas reais na safra passada. O clima guardado tem no máximo 400 dias, e só os dias desde a 1ª busca de cada ponto.

**E4 entregue (10/12/2026):**
- Tabela `fito_previsao_diaria` (uma linha por fazenda × doença × dia da rodada × dia alvo; as rodadas antigas ficam para comparar) e módulo `irf.py`, na mesma rodada diária.
- O IRF do dia vai para `fito_indice_diario.irf`/`irf_faixa`.
- Fórmula, para d+1 a d+5:
  - `irf_dia = 100 × favorabilidade × pressão de hoje × (1 − proteção) × confiança`.
  - Favorabilidade = soma das severidades dos eventos **previstos** que terminam no dia, com teto 1.
  - Pressão de hoje = a mesma do IIH.
  - Proteção = 0 até a E5.
  - Confiança = 1,0 / 0,9 / 0,8 / 0,7 / 0,6 pela distância. As horas favoráveis **só por causa da chuva** (UR abaixo do mínimo) valem a probabilidade de chover no dia.
  - IRF = o maior dos 5 dias. Faixas padrão 25/50/75.
  - Todos esses números são provisórios (P4).
- A probabilidade de chuva vem da que já fica guardada (`weather_forecast.prob_chuva_guardada`), sem consulta nova.
- Tela Master:
  - selo do IRF;
  - quadro de 5 dias (horas favoráveis, evento previsto, chuva, probabilidade, confiança, favorabilidade, IRF);
  - tabela "Acerto das previsões": por faixa do IRF previsto, quantos dias tiveram evento observado, desta fazenda e de todas. É a comparação do critério de aceite, a olhar depois de 2–3 semanas em sombra.

**Todas as doenças do Brasil (10/12/2026, pedido do Alan):**
- Cada doença do grupo "Brasil" de Doenças e Culturas (mesma regra de país da tela) ganha sozinha um modelo em modo sombra, com a germinação e as culturas de lá. Se a germinação estiver em branco, usa a pesquisa do site pelo nome científico (a mesma da mancha-alvo na E1); sem pesquisa, o modelo fica "⚠ falta: …" e não é calculado. Isso aparece no resumo da rodada, não como erro.
- `segue_cadastro`: enquanto marcado, o que muda em Doenças e Culturas muda no modelo. Campo em branco lá nunca apaga valor do modelo. Mudar temperatura, umidade, molhamento, água livre ou culturas na tela do motor deixa o modelo independente; marcar de novo copia na hora.
- Só fazendas do Brasil entram no motor (país escolhido na fazenda; sem escolha, pela coordenada).
- Doença sem esporos na fazenda (não monitorada pelo BioScout, ou lida só longe dali): o IIH/IRF usa a **pressão assumida** do modelo, campo novo `pressao_sem_monitoramento`, padrão 1. Com isso o índice fica só climático, e a tela marca "assumida". Provisório (P4).
- Tela: modelos agrupados por cultura e recolhidos. Na lista de fazendas, as colunas "IIH alto" e "IRF alto". Por fazenda, um **painel com todas as doenças** (esporos, tendência, eventos de 30 dias, IIH, IRF), da mais urgente para a menos; clicar abre o detalhe de uma doença.
- Volume: uma série por fazenda × doença. A 1ª rodada completa grava todo o histórico (~430 dias por par).

**Dados faltantes e base sem duplicação (10/12/2026, pedido do Alan):**
- Busca da germinação em camadas (`_buscar_germinacao`): nome científico, nome em inglês, nome em português e apelidos comuns (`_APELIDOS_GERMINACAO`, ex.: "Two Celled Spore"/"Septoriose" → *Septoria*). Botão **"Buscar dados faltantes"** na tela grava o que achar só nos campos vazios de Doenças e Culturas. O que nada acha vai para a caixa "Precisa de validação do agrônomo".
- Oídio (água livre atrapalha, sem horas de molhamento): no motor, molhamento = 6 h seguidas de UR alta sem chuva (`FITO_HORAS_UR_SEM_MOLHAMENTO`). Provisório (P4); Doenças e Culturas não muda.
- **Germinação sem cópia:** o modelo ativo que segue Doenças e Culturas não guarda temperatura, umidade, molhamento, água livre nem culturas; lê de lá na hora (`models._fito_com_cadastro`). O valor guardado só vale onde o cadastro está em branco. Ajustar na tela (deixa de seguir) grava tudo; "Nova versão" guarda na versão antiga os valores daquele momento. Substitui o "campo em branco lá nunca apaga" acima: em branco lá e sem pesquisa = "falta".
- **Previsões com mais de 30 dias** viram um resumo do acerto por fazenda, doença e faixa (`fito_acerto_resumo`) e o detalhe é apagado a cada rodada (`fito_limpar_previsoes`). O "Acerto das previsões" soma o detalhe e o resumo.

**Clima histórico, registro de campo e análises (10/12/2026, pedido do Alan):**
- **Clima histórico:** a base de arquivo da Open-Meteo (`weather_forecast.buscar_arquivo`, reanálise) completa as horas de cada ponto Open-Meteo de 01/10/2025 até o 1º dia do arquivo de clima, em lotes de 31 dias (`inteligencia/clima_historico.py`). Fica em `fito_clima_horario` (um registro por ponto e dia, só o que o arquivo de clima não tem). A rodada diária busca aos poucos, até `LIMITE_ARQUIVO` (5.000) consultas do dia; o botão "Buscar clima histórico agora" faz o mesmo na hora. Quando chega clima novo, o motor refaz o histórico inteiro.
- **Registro de campo** (aba Manejos, cada fazenda): data, doença, apareceu sim/não, severidade %, talhão, estádio e observação (`fito_registro_campo`). Usuário só registra nas fazendas liberadas para ele.
- **Análise sem registro de campo** (tela Inteligência, detalhe da doença, todas as fazendas): em cada dia com leitura de esporos, se nos 7 dias seguintes a média de 3 dias subiu 50% (e 1 esporo/m³) e se apareceu Perigo, separado pela faixa do IIH do dia e por dia com/sem evento favorável (só clima). Se o motor estiver certo, as faixas altas têm mais subidas que "todos os dias".
- **Comparação com o campo:** cada registro × o maior IIH dos 14 dias antes (alerta = Médio ou mais): acerto, sem alerta, alerta a mais.
- **Base para análise (CSV):** uma linha por fazenda × doença × dia com clima, esporos, pressão, eventos, IIH, IRF e o registro de campo do dia (abre no Excel).

**E5 — aplicações + proteção (10/12/2026, aprovada pelo Alan):**
- Decisão P6: **a tela de Manejos não muda**. O motor lê "Dados de Aplicações" a cada rodada (`inteligencia/aplicacoes.py`), sem copiar para outra tabela: data escrita vira data; "25DAP" (ou "25 DAP"/"DAP 25") vira data pela data de plantio do mesmo talhão em Dados de Plantio da mesma safra (sem talhão, só se a safra tem uma data de plantio). O que não converte aparece na tela Inteligência com o motivo, para completar em Manejos. As tabelas `fito_aplicacao`/`fito_produto_residual` do plano original não foram criadas (evita dado duplicado).
- Regra de proteção (Alan, provisória até P4): 14 dias de residual para químico e biológico, caindo de 100% a 0; chuva acumulada de 50 mm ou mais nas 96 h depois da aplicação (contadas do meio-dia) corta 30% da proteção que sobra. Campos editáveis por doença em "Proteção da cultura" (`residual_padrao_dias`, `residual_biologico_dias`, `chuva_lavagem_mm`, `lavagem_horas`, `lavagem_corte`). Proteção da fazenda = a maior entre as aplicações de qualquer talhão.
- IIH: cada dia conta severidade × pressão × (1 − proteção). IRF: irf_dia × (1 − proteção do dia alvo); a previsão usa a chuva prevista para a lavagem. Proteção gravada em `fito_indice_diario.protecao` e `fito_previsao_diaria.protecao`/`protegido`.

**E6 — alertas inteligentes (10/12/2026, aprovada pelo Alan):**
- Decisão P8: **só na tela Inteligência Fitossanitária, para o Master, em modo sombra**. Cliente, abas Alertas/Recomendações e relatórios não mudam.
- Regras iniciais (provisórias, P4; editáveis na tela — ligar/desligar, gravidade e números): **Preparar aplicação** (algum dos próximos 5 dias com IRF ≥ 50 e proteção < 30%), **Vistoriar: possível infecção latente** (evento com severidade ≥ 1 nos últimos 3 dias e IIH ≥ 50), **Inóculo crescente** (esporos subindo 3 dias seguidos), **Proteção acabando** (protegida hoje, proteção < 20% em até 3 dias e IRF ≥ 25 depois) e **Falta de dado** (técnico, por fazenda: sem leitura do BioScout há 7 dias ou mais, ou clima do dia vindo da reserva quando a fazenda tem estação oficial).
- Deduplicação: um alerta por fazenda + doença + regra enquanto a condição continua (só atualiza o texto e o período); a condição acabou = resolvido sozinho; visto ou resolvido na mão que piora (faixa do IRF/IIH, status dos esporos, dias sem leitura) volta a aberto. Estados aberto/visto/resolvido.
- A 1ª rodada e "Refazer todo o histórico" simulam os últimos 30 dias (lista para o Alan revisar o período em sombra). As regras leem só o que já está gravado (índices, inóculo, eventos, previsões); nenhuma consulta nova de clima. Tabelas `fito_regra_alerta` e `fito_alerta` (com `condicao`, `nivel`, `nivel_visto` para a deduplicação).

Ordem de segurança:
- E1 a E4 só **leem** dados existentes e gravam em tabelas novas, com risco zero para os dados atuais.
- E5 é a primeira etapa que toca uma tela existente, e deve ser feita com cuidado e por último entre as fundações.

---

## 7. Pontos críticos

### 7.1 Dados já disponíveis
- Contagem diária de esporos de *Corynespora* spp. por estação BioScout, desde 10/2025, com limiares Atenção/Perigo do próprio BioScout.
- Clima horário (temperatura, UR, chuva, vento) por fazenda: até 400 dias guardados; previsão horária de 7 dias; chuva média de 3 modelos e probabilidade.
- Estações oficiais (medidas) onde há integração.
- Cultura por safra, plantio (texto) e aplicações (texto) em Manejos.
- Parâmetros de germinação por doença.
- Guia de manejo e base de fungicidas (Agrofit/ADAPAR), incluindo ingredientes ativos.
- Fazendas estimadas por IDW; planos e permissões; infraestrutura de PDF/Drive.

### 7.2 Dados a integrar
- **Spray logs do BioScout** (existem na API, não são buscados pelo site): possível fonte automática de aplicações. **⚠ PENDÊNCIA:** confirmar uso real e formato.
- **Grupo FRAC / modo de ação** por ingrediente: a base Agrofit tem ingredientes, mas **⚠ PENDÊNCIA:** confirmar se tem grupo químico/FRAC. Se não tiver, montar uma tabela de apoio.
- **Histórico de clima anterior à 1ª busca de cada ponto:** o 1º acesso traz só 92 dias. Para IIH de safras passadas, usar a API histórica da Open-Meteo (archive). Isso tem custo de cota e precisa de autorização de rede.
- **Ponto de orvalho / déficit de pressão de vapor:** a Open-Meteo oferece (`dew_point_2m`); pode melhorar a inferência de molhamento. É um acréscimo opcional em `_HOURLY_CAMPOS` e aumenta a cota.

### 7.3 Dados a coletar (hoje inexistentes ou não estruturados)
- **Data real de cada aplicação** (hoje texto livre; "25DAP" exige `data_plantio` válida) e **talhão** consistente entre plantio e aplicação.
- **Produto e dose** de forma estruturada (hoje nomes soltos em várias linhas).
- **Estádio fenológico** (não existe hoje). É importante para o risco da mancha-alvo, que se agrava no fechamento das entrelinhas e no período reprodutivo. Pode ser estimado por DAP + ciclo ou informado.
- **Cultivar e sua suscetibilidade** (a variedade existe em `farm_plantio`, mas sem classe de suscetibilidade).
- **Severidade observada em campo** (vistoria): indispensável para **validar** IIH/IRF. Sem isso não há como medir acerto do modelo.
- **Molhamento foliar medido** (sensor) em pelo menos algumas fazendas de referência, para calibrar a inferência por UR/chuva.

### 7.4 Parâmetros agronômicos que precisam de validação científica
- Temperatura mínima/ótima/máxima e molhamento mínimo para infecção de *C. cassiicola* em soja.
  - Os valores atuais (25–30 °C, UR ≥ 90%, 12 h) estão no código **sem referência bibliográfica registrada**: **⚠ PENDÊNCIA**.
- Se o molhamento deve ser contado como horas **contínuas** (evento) ou **acumuladas** (como hoje), e a tolerância de interrupção.
- Relação entre concentração de esporos no ar e risco (o limiar 50/200 é do BioScout; **⚠ PENDÊNCIA:** como foi calibrado).
- Período latente (janela do IIH) e decaimento.
- Período residual por ingrediente/mistura e chuva de lavagem.
- Pesos e faixas de IIH/IRF: definir com especialista e calibrar com dados de severidade.
- Influência de estádio fenológico e cultivar.
- Resistência de *C. cassiicola* a grupos de fungicidas (ex.: QoI, carboxamidas): afeta recomendação, não o índice. **⚠ PENDÊNCIA** com fonte (ex.: ensaios cooperativos Embrapa).

Fontes candidatas já citadas no projeto: Embrapa Soja (Doc. 256, 2023) e Fundação Rio Verde (`protocolo_manejo.py`).

### 7.5 Limitações das fontes climáticas
- Open-Meteo é **modelo** (grade), não medição. UR e chuva locais podem divergir muito da lavoura (chuva convectiva no MT).
- **Não há molhamento foliar**; a inferência por UR ≥ 90% tende a superestimar à noite e subestimar o orvalho.
- Cota diária gratuita: o motor não pode aumentar chamadas. Tudo vem do que já é buscado. A API histórica (archive) também conta na cota.
- A reserva MET Norway não tem probabilidade de chuva e cobre outra resolução: resultados em dias de reserva devem ser marcados com qualidade menor.
- Estações oficiais podem estar longe da fazenda (o site já mostra a distância), e falhas de comunicação deixam buracos.
- A previsão perde confiança do d+3 ao d+5: o IRF precisa de fator de confiança.
- O clima do BioScout é modelo e não deve ser usado (decisão registrada em 16/10/2026).

### 7.6 Riscos técnicos
1. **Desempenho:** processamento pesado na thread do site (1 processo, 4 threads) pode deixar as telas lentas.
   - Mitigação: rodar de madrugada, em lotes, e antecipar a Fase 2 (worker separado) se necessário.
2. **Chave por nome de fazenda:** renomear exige incluir as tabelas `fito_*` nas cascatas (`_VIRTUAL_FARM_RENAME_TABLES`, fusão/renomeação de doença). Esquecer = dados órfãos.
3. **Arquivos em disco** (CSV/JSON) e SQLite único: crescimento do histórico. Tabelas por dia × fazenda × doença crescem de forma previsível (5 mil fazendas × 5 doenças × 365 = ~9 milhões de linhas/ano no cenário-meta), o que reforça a migração ao Postgres (Fase 1).
4. **Dados de teste e produção:** o histórico local está defasado. A validação deve usar backup de produção restaurado no QAP (já existe a tela).
5. **Confiança do cliente:** exibir índice não validado pode gerar decisão errada de aplicação. Por isso o modo sombra e a aprovação explícita (E8), além do aviso "não substitui avaliação do agrônomo" (já usado nos relatórios).
6. **Coerência com o que já é mostrado:** o cliente já vê "Risco de infecção" e "Nível de ação". Se os índices novos discordarem sem explicação, geram confusão. Até a publicação, documentar as diferenças e decidir se substituem ou complementam.
7. **Conversão das aplicações antigas:** texto livre ambíguo. Nunca sobrescrever o original e marcar o que não converteu.
8. **Corte "Ver dados a partir de"** por usuário: os índices são calculados sem corte (processamento de fundo). As telas devem aplicar o corte na exibição, como já fazem com as leituras.
9. **Busca do BioScout depende de acesso às telas** (confirmado): o motor diário precisa de uma busca agendada antes de rodar. Será um acréscimo pequeno no agendador, feito na E1, sem mudar a busca em si.

### 7.7 Pendências (consolidado — não confirmadas no código)

| # | Pendência | Com quem |
|---|---|---|
| P1 | Unidade de `concentration` e janela de amostragem por aparelho | BioScout |
| P2 | Como os limiares 50/200 da mancha-alvo foram calibrados | BioScout |
| P3 | Uso real e formato dos spray logs | BioScout / Alan |
| P4 | Referência bibliográfica dos parâmetros 25–30 °C / 90% / 12 h | Agrônomo responsável |
| P5 | Grupo FRAC na base Agrofit | Verificar a base de produção |
| P6 | Decisão: tela de Aplicações grava nos dois formatos ou é substituída | Alan |
| P7 | Quem valida os parâmetros (responsável técnico) e como a severidade de campo será coletada | Alan |
| P8 | Canal de entrega dos alertas (WhatsApp de relatórios foi desligado) | Alan |
| P9 | Plano(s) que terão o módulo e se o relatório semanal substitui algum diário | Alan |
| P10 | Quantidade atual de estações e fazendas em produção (local mostra 8 estações) | Backup de produção |

---

## 8. Estimativa de complexidade e dependências

Estimativas relativas para 1 desenvolvedor com o fluxo atual (teste, QAP, PR). Não incluem o tempo de validação agronômica nem o período em modo sombra, que dependem de calendário de safra.

| Etapa | Complexidade | Estimativa | Dependência externa |
|---|---|---|---|
| E0 Validação científica | Média (não técnica) | 1–3 semanas de calendário | Agrônomo, BioScout |
| E1 Fundação | Média | 4–6 dias | — |
| E2 Pressão de inóculo | Baixa/Média | 3–4 dias | — |
| E3 Eventos + IIH | Alta | 6–9 dias | Parâmetros E0 |
| E4 IRF + previsão 5 dias | Média | 4–6 dias | E3; 2–3 semanas em sombra |
| E5 Aplicações + proteção | Alta | 7–10 dias | Decisão P6, residual (E0) |
| E6 Alertas | Média | 4–6 dias | E4, E5 |
| E7 Relatório semanal | Média | 4–6 dias | E6 |
| E8 Publicação | Baixa (técnica) / Alta (validação) | 2–3 dias + validação de campo | Dados de severidade |
| E9 2ª doença | Baixa | 1–2 dias + validação | Parâmetros da doença |

Dependências entre o projeto e o plano de escala (CLAUDE.md):
- Pode começar **antes** da Fase 1 (Postgres), mas as tabelas `fito_*` devem seguir o padrão já planejado para a migração: SQL portável e `conn.commit()`.
- Recomendo que **E3/E4 em produção** coincidam com a **Fase 2** (worker separado), ou que o job rode em horário de pouco acesso, por causa do processamento.
- Com o volume-meta (5 mil fazendas), as tabelas diárias exigem índices por (`site_name`, `doenca_en`, `data`) desde a criação.

---

*Próximo passo sugerido: o Alan revisa este documento, responde às pendências P1–P10 (principalmente P4, P6 e P7) e aprova a etapa E1. Nada será implementado antes disso.*
