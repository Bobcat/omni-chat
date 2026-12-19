# OmniChat-backend: structuur en architectuur

Dec 12, 2026 · @Gunnar

## Stand na de koppeling met Sandbox Pool

Dit document bewaart de architectuurreview van commit `c122336`. De
bevindingen, voorstellen en bijlagen verderop beschrijven die momentopname.
De huidige werkafspraken staan in [AGENTS.md](../AGENTS.md).

| Bevinding | Huidige stand |
| --- | --- |
| 1. Fouttypes | Afgerond. De runner-client en attachments hebben eigen fouttypes. |
| 2. `ChatTurn` | Afgerond. Het type staat in `app/conversation/model.py`. |
| 3. Promptopbouw | Afgerond. De conversatielaag stelt de instructies samen. |
| 4. Registratie van tools | Afgerond. `tool_selection.py` stelt de toolset samen. De controller gebruikt het toolcontract. |
| 5. Splitsen van routes | Open. De routes staan in `app/main.py`. |
| 6. Plaats van transcriptie | Open. De orchestratie staat in `app/conversation/transcription.py`. |
| 7. Runnerprotocol | De client in `app/upstreams/sandbox_pool/` volgt het [Unix-socketprotocol van Sandbox Pool](https://github.com/Bobcat/sandbox-pool/blob/main/docs/local-pool.md). |
| 8. Runnerstructuur | Profielen en sandboxbeheer staan in [Sandbox Pool](https://github.com/Bobcat/sandbox-pool). De oude `runner/`-map is uit OmniChat verwijderd. Zie het [omschakelplan](sandbox-pool-cutover.md). |

`run_python` kan één geautoriseerde CSV alleen-lezen openen als `/input.csv`.
`inspect_csv` is als modeltool verwijderd. `create_csv` maakt downloads.
Bestanden schrijven vanuit `run_python` blijft een ontwerpbesluit.

[`AGENTS.md`](../AGENTS.md), [`CLAUDE.md`](../CLAUDE.md) en
[`tests/test_architecture.py`](../tests/test_architecture.py) staan onder versiebeheer.

## Samenvatting

De grote lijnen kloppen, maar de imports binnen `app/` volgen de lagen niet die de boom belooft. `app/` en `runner/` zijn netjes gescheiden en het tool-contract is goed opgezet. Tegelijk is `ToolError` een algemeen fouttype geworden, waardoor `tools` in een kring hangt met zowel `upstreams` als `attachments`. Daarnaast hangen de opslag en de attachments af van de controller, en stelt de LLM-client zelf de prompt samen. Omdat de architectuur nergens expliciet of afdwingbaar vastligt, nemen coding agents die uitzonderingen over als patroon.

De eerste prioriteit is de afhankelijkheid van de controller en het toolcontract verkleinen. Verplaats eerst `ChatTurn`, scheid daarna de fouttypes en test wat zowel de chatgebruiker als de uploadclient bij een fout ziet. Bijlage C maakt de betrokken importgrenzen controleerbaar. De bestaande, ongevolgde `AGENTS.md` op dc2 bevat al afspraken over sandboxing, Git en reviews. Neem die mee wanneer de architectuurregels onder versiebeheer komen.

Twee aanbevelingen vragen een eigen ontwerpbesluit: welke bestanden een Python-job mag lezen en publiceren, en hoe twee afzonderlijk geïnstalleerde diensten gedeelde protocolcode zouden ontvangen. De huidige CSV-tools en de twee IPC-implementaties blijven in gebruik zolang die vragen openstaan.

Geanalyseerd: `app/` en `runner/` op `main` bij `c122336` na merge #27 (12 december 2026). De eerste versie van dit document ging uit van merge #23. In de vier merges daartussen, voor CSV-bijlagen en -uitvoer, kwamen er drie nieuwe overtredingen en een tweede kring bij.

## Wat goed is

De indeling bovenaan weerspiegelt het systeem al goed; de problemen zitten binnen `app/`.

- **Twee programma's, twee mappen.** `app/` is de FastAPI-backend, `runner/` een aparte, geprivilegieerde dienst met eigen systemd-units die sandboxjobs in gVisor draait. Daarnaast `static/`, `tests/`, `docs/` en `config/`.
- **De vertrouwensgrens staat ook in de code.** `runner/` importeert niets uit `app/`; de twee praten alleen via een Unix-socket.
- **Een goed tool-contract.** `tools/contract.py` definieert `Completed` en `Deferred` als uitkomsten, `PreparedCall` voor de uitvoering en een `ReplyTool`-protocol met definitie, beschikbaarheid, instructies, voorbereiding en afronding. Daarmee kan de tool-lus tools behandelen zonder ze te kennen.
- **Kleine modules.** Het grootste bestand is `main.py` met 783 regels; de rest van `app/` blijft onder de 400.
- **Ontwerp en tests zijn serieus genomen.** Er zijn designdocs per onderwerp en tests die de app-kant en de runner-kant samen laten draaien, zoals `tests/test_python_probe.py`.

## Afhankelijkheden

De imports tussen de packages volgen grotendeels de lagen van boven naar beneden, op vijf plekken na. Twee daarvan maken er een kring van.

&#91;embedded content: imports tussen packages in app/ en runner/ op main na merge #27 · 5 overtredingen\]

De rode pijlen en de rode regels in de vakken zijn de bevindingen 1 tot en met 3 hieronder; op moduleniveau zijn het zes imports. De kringen lopen via `tools`: die laag gebruikt `upstreams` en `attachments`, en beide gebruiken op hun beurt `ToolError` uit `tools`. `main.py` importeert als compositiewortel terecht alles; de pijlen daarvandaan staan er alleen naar `conversation` en `attachments` om de tekening leesbaar te houden. Dat `conversation` en `tools` `prompts.py` gebruiken, is in orde en niet getekend; dat `upstreams` het doet, niet.

## Bevindingen in app/

Zes punten waar de code afwijkt van de lagen die de boom suggereert. De eerste drie breken een importrichting; de andere drie maken de structuur onduidelijker dan nodig.

| # | Bevinding | Waar | Voorstel |
| --- | --- | --- | --- |
| 1 | `ToolError` is een algemeen fouttype geworden; daardoor hangt `tools` in een kring met `upstreams` én met `attachments` | `upstreams/runner/client.py`, `attachments/service.py` en `attachments/inspection.py` gooien `ToolError` uit `tools/contract.py`, terwijl `run_python`, `inspect_csv` en `create_csv` juist de runner-client en attachments gebruiken | Elke laag eigen fouttypes (`RunnerError`, `AttachmentError`; `InvalidCSV` bestaat al); tools vertalen ze naar `ToolError`; de uploadroute houdt haar eigen HTTP-foutafhandeling |
| 2 | Store en attachments hangen af van de controller | `conversation/store.py` en sinds de CSV-functie ook `attachments/service.py` importeren `ChatTurn` uit `conversation/controller.py` | Verplaats `ChatTurn` naar `conversation/model.py`, waar controller, store en attachments van afhangen |
| 3 | De LLM-client stelt de prompt samen | `upstreams/llm_pool.py` importeert `prompts` en plakt de instructies voor assistent, voice, interruptie en klok aan elkaar | Samenstellen in de conversatielaag (`conversation/instructions.py`); de client krijgt de instructies als parameter |
| 4 | De controller kent web search apart | `conversation/controller.py` importeert `WebSearch` en `SearchTurn`, heeft een `web_search`-veld en zet die tool vooraan; `inspect_csv`, `run_python`, `create_csv` en `transcribe_audio` komen via `extra_tools` uit `main.py` | Eén registry van `ReplyTool`s; web search wordt een gewone tool met een eigen budget |
| 5 | `main.py` doet te veel | 783 regels (was 616): alle routes, de eigendom- en origin-checks (`guest_owner`, `owned_chat`, `same_origin`), de afhandeling van uploads, en in `send_message` de voorwaarden welke tools een beurt krijgt, inclusief die voor CSV | Routers per gebied in `app/api/`, de checks in een eigen module, de toolkeuze per beurt naar de tool-registry |
| 6 | Transcriptie zit in `conversation/` | `conversation/transcription.py` stuurt de ASR-worker aan, laat mp3's via de runner inspecteren en vraagt een samenvatting aan de LLM | Een eigen package `app/transcription/`, net als `attachments/` |

Punt 4 staat al als voornemen in `docs/audio-transcription-design.md`: "Replace that coupling with registered tool handlers." Dat alle prompttekst in één bestand staat (`prompts.py`), is een prima keuze voor review; het probleem bij punt 3 is alleen wíe de tekst samenstelt.

## Bevindingen in runner/

Als dienst is `runner/` goed afgebakend. De twee bevindingen gaan over het contract met `app/` en over namen die de geschiedenis van de probe meedragen.

**7. Het draadprotocol staat er twee keer in.** `app/upstreams/runner/ipc.py` en `runner/fixture_ipc.py` definiëren allebei de framing (`struct "!I"`), de peer-credentials (`"=iII"`), `_read_exact` en `_unique_fields`. Tests zoals `tests/test_python_probe.py` laten beide kanten samen draaien, dus een afwijking valt waarschijnlijk op. Maar de definitie moet nog steeds op twee plekken met de hand gelijk blijven.

Sinds de CSV-functie haalt ook `tools/create_csv.py` limieten en validatie uit de runner-client (`MAX_CODE_BYTES`, `valid_code`, `valid_runner_text`). Dat zijn regels van het protocol, geen gedrag van de client.

Een gedeelde protocolmodule is een optie. `pyproject.toml` neemt alleen `app` en `app.*` op in het installatiepakket. Een import van `runner.protocol` die vanuit de checkout werkt, kan daardoor na installatie mislukken. Houd voorlopig de app-client en runner afzonderlijk installeerbaar en toets beide uiteinden met dezelfde geldige en ongeldige protocolberichten. Beslis pas over delen als vastligt welk pakket de module levert, welke versies samen werken en hoe elke dienst buiten de checkout wordt geïnstalleerd en getest.

**8. Namen uit de probe-tijd.** `fixture_ipc.py` zit in het productiepad van `launcher.py`, met `FixtureRequest` als basisklasse van `Mp3Request` en `PythonRequest`, en sinds de CSV-functie ook van `CsvRequest`, die weer van `PythonRequest` erft. Voor een lezer, en zeker voor een agent, betekent "fixture" testcode. `fixed_profile.py` heeft hetzelfde probleem: het bevat naast de vaste probe ook algemene verificatie van assets (`trusted_file`, `verify_assets`) die de launcher voor alle jobs gebruikt, terwijl de vaste probe volgens `docs/fixed-python-ui-probe.md` alleen nog voor testfixtures bestaat. Er zijn nu een `mp3_profile.py` en een `csv_profile.py`, maar het Python-profiel heeft nog geen eigen module en lijkt verspreid over `launcher.py`, `fixture_ipc.py` en `nested_runtime.py`.

Voorstel:

- Bij een functionele wijziging aan de runner kan `fixture_ipc.py` intern een productiegerichte naam krijgen, met `JobRequest` als basistype. Een interne hernoeming maakt de module nog geen gedeeld pakket.
- De algemene verificatie uit `fixed_profile.py` gaat naar `runner/assets.py`.
- Profielen krijgen een eigen map: `runner/profiles/python.py`, `mp3.py` en `csv.py`.
- Wat alleen voor tests bestaat (de vaste probe), gaat naar `tests/`, of naar een profiel dat in naam en docstring duidelijk zegt dat het alleen voor tests is.

## Tools: weinig en algemeen

**Ontwerpvoorstel.** Bestandstoegang voor `run_python` kan filteren, sorteren en tonen van CSV-rijen mogelijk maken met dezelfde tool. Dat wijzigt zowel het productgedrag als de vertrouwensgrens tussen app en runner. De beslissing hoort in een apart ontwerp.

**Nu.** `run_python` krijgt alleen code mee: geen bijlagen als invoer en geen manier om een bestand als uitvoer aan de chat toe te voegen. Daarom is elke bestandsbewerking een eigen tool. `inspect_csv` draait in de sandbox een vast programma dat rijen en kolommen telt, en bij `create_csv` geeft het model alle cellen als argument mee. Een tool om regels in de chat te tonen volgt daar logisch uit, en daarna een voor filteren en een voor sorteren.

**Voorstel.**

- **Invoer.** De app controleert eigenaar, chat en geselecteerde bijlagen voor de actieve beurt. Alleen die bestanden verschijnen alleen-lezen onder `/input/` van die job.
- **Uitvoer.** De job schrijft onder een eigen `/output/`. Leg grenzen vast voor aantal, formaat en grootte. Een vertrouwde inspectiestap in de sandbox parseert de uitgevoerde bestanden. De app controleert het begrensde resultaat en koppelt de gevalideerde uitvoer aan de eigenaar, chat en opgeslagen beurt. Bij afwijzing of afbreken verschijnt geen downloadbare bijlage.
- **Regels tonen.** Het model kan een begrensd voorbeeld als Markdown-tabel teruggeven. Sinds #27 rendert de chat dat weer.
- **Automatische samenvatting.** Onderzoek of een begrensde preview in `turn_notes` toolaanroepen bespaart. De huidige inspectiestap retourneert alleen aantallen. Koppen en voorbeeldcellen zijn bestandsinhoud; leg vast bij welke modellen en beurten die inhoud mag worden meegestuurd.

- **Instructies**: wat het model over CSV moet weten (paden, eerst een klein voorbeeld bekijken, een maximum aantal regels per tabel, scheidingstekens en encoding) gaat mee als er een CSV bij de beurt zit, via het bestaande `instructions(offered)`. Zodra OmniChat skills heeft, wordt dat een CSV-skill, eventueel met een hulpscript in het sandbox-image.

| Tool | Waarom het een tool is |
| --- | --- |
| `run_python` | Rekenen, lezen en schrijven in de sandbox; met `/input/` en `/output/` kan het de beoogde CSV-bewerkingen uitvoeren |
| `web_search` | Netwerk buiten de sandbox, met een eigen budget en bronvermelding |
| `transcribe_audio` | Langlopende job bij de ASR-worker, buiten de sandbox |

De tabel beschrijft de mogelijke uitkomst. Beslis per CSV-tool over verwijdering nadat de isolatie, opslag en gebruikerstaken met de gebruikte modellen zijn getoetst.

**Kanttekeningen.**

- `runner/csv_profile.py` gebruikt `_csv` in plaats van `csv`, wat erop wijst dat de Python in de sandbox bewust minimaal is. Bepaal eerst welke libraries `run_python` krijgt: minstens de standaard `csv`, mogelijk pandas.
- Elke `run_python`-aanroep start een gVisor-gast. Meet hoeveel starts een automatische samenvatting in de praktijk bespaart.
- Of Qwen4 en Gemma 4 betrouwbaar CSV-code schrijven, meet je in de evals: dezelfde taken met en zonder instructies. Gaat een veelvoorkomende bewerking structureel mis, dan is de volgorde:
  1. **De instructies of skill verbeteren.** De meeste fouten zijn kennisfouten: een verkeerd scheidingsteken, het hele bestand printen, encoding, een library verkeerd gebruiken.
  2. **Een getest hulpscript in de skill**, bijvoorbeeld `csv_preview.py` of `csv_filter.py`, dat het model met een paar argumenten via `run_python` aanroept. Dat helpt als het model de aanpak kent maar de code niet betrouwbaar schrijft.
  3. **Pas daarna een echte tool**: als het model zelfs het script niet goed aanroept, als de engine de argumenten moet afdwingen met een strikt schema, of als de omweg via `run_python` voor een veelgebruikte bewerking te traag is.
- CSV is daarmee een goede aanleiding om skills in OmniChat te bouwen. Tot die tijd gaan dezelfde instructies voorwaardelijk mee via `prompts.py`; zodra ze meer dan een paar regels worden of er een tweede domein bij komt (pdf, audio), is het mechanisme het waard.

Werk de toolafspraken in `AGENTS.md` bij zodra het besluit over bestandstoegang en de CSV-tools is genomen.

## Waarom coding agents de structuur niet volgen

De architectuur staat nergens expliciet en niets faalt als een agent haar breekt. Sterke agents doen dan wat ze in de code om zich heen zien.

- **Lokale afspraken ontbreken in een verse checkout.** De bestaande `AGENTS.md` op dc2 is ongevolgd. Een nieuwe clone of worktree krijgt de afspraken over sandboxing, Git en reviews daardoor niet mee.
- **De architectuur is impliciet.** Ze staat in de boom en verspreid over 13 designdocs, waarvan er veel de status "proposed" hebben. Het diagram in `docs/voice-assistant-architecture.md` toont nog alleen een "Web search handler": geen runner, geen attachments, geen transcriptie. Een agent kan niet zien welk document de huidige stand beschrijft.
- **Uitzonderingen worden sjablonen.** Agents kopiëren het dichtstbijzijnde voorbeeld. Twee manieren om een tool te registreren, of een client die prompts importeert, zijn voor een agent gewoon twee geldige patronen.
- **Tests controleren gedrag, niet structuur.** Een import in de verkeerde richting laat alle tests groen.
- **Een agent ziet alleen wat hij opent.** Bij een taak in `tools/` ziet hij de regels voor `upstreams/` niet, tenzij ze in een bestand staan dat altijd geladen wordt, zoals AGENTS.md.

Hoe snel dat gaat, laat de CSV-functie zien. In vier merges kwamen er drie nieuwe overtredingen bij, en elk volgt een patroon dat er al was. `attachments/service.py` haalt `ChatTurn` uit de controller, zoals de store al deed. En `attachments/service.py` en `attachments/inspection.py` gooien `ToolError`, zoals de runner-client al deed. Daarmee ontstond een tweede kring, tussen `tools` en `attachments`. Geen van die wijzigingen ziet er los gezien fout uit.

De remedie is daarom tweeledig: de regels kort en altijd zichtbaar (AGENTS.md), en afdwingbaar (een architectuurtest).

## Voorgestelde doelstructuur

Deze schets toont mogelijke bestemmingen. De wijzigingen aan de API, transcriptie en runner hebben lagere prioriteit. Het stappenplan geeft aan welke keuzes nog openstaan.

```
app/
  main.py              # alleen bedrading: settings, clients, routers
  api/                 # routers per gebied + eigendom- en origin-checks
    conversations.py
    files.py
    jobs.py
    voice.py
    ownership.py
  conversation/
    model.py           # ChatTurn en andere domeintypes
    controller.py      # de tool-lus; kent geen individuele tools
    instructions.py    # stelt de systeemprompt samen
    store.py
    live_voice.py
    realtime_turn_engine.py
  tools/
    contract.py
    registry.py        # welke tools een beurt krijgt
    run_python.py      # nu alleen code; bestands-I/O is een ontwerpvoorstel
    inspect_csv.py     # in gebruik zolang de vervanging niet is aangetoond
    create_csv.py
    web_search.py
    transcribe_audio.py
  attachments/         # service, storage, validatie per formaat; eigen fouttypes
  transcription/       # nu conversation/transcription.py
  upstreams/           # pure clients met eigen fouttypes
    llm_pool.py
    asr_pool.py
    asr_worker.py
    tts_pool.py
    runner/            # client.py en ipc.py
  prompts.py           # alle prompttekst, centraal
  config.py
runner/
  fixture_ipc.py       # eigen runnerprotocol; distributie van gedeelde code is open
  assets.py            # algemene verificatie uit fixed_profile.py
  profiles/
    python.py
    mp3.py
    csv.py
  launcher.py
  nested_runtime.py
  gvisor_lifecycle.py
  recovery.py
  service.py
  status.py
```

**Afhankelijkheidsregels**

1. In `app/` wijzen imports één kant op: `main` → `api` → `conversation` → `tools` → `upstreams`.
2. Runner en attachments krijgen eigen fouttypes. De tool zet die om naar een toolfout en de uploadroute naar de bestaande HTTP-respons.
3. `upstreams/` kent geen tools, prompts of conversaties. Een client krijgt instructies als parameter.
4. `attachments/` en `transcription/` gebruiken `conversation.model`, `conversation.store` en `upstreams`, nooit de controller of `tools`. Tools mogen `attachments` wel gebruiken.
5. Alleen `main.py` mag alles importeren.
6. App en runner houden hun eigen importgrens. Een toekomstige uitzondering voor gedeelde protocolcode vereist een distributiebesluit.
7. Tools worden op één plek geregistreerd (`tools/registry.py`), inclusief de voorwaarden wanneer een beurt ze krijgt; de controller kent geen individuele tools.
8. Toets een generieke bestandstool aan de huidige CSV-taken en beveiligingsgrenzen. De uitkomst bepaalt welke tools nodig zijn.

9. Prompttekst staat in `prompts.py`; samenstellen gebeurt in `conversation/instructions.py`.
10. Code die alleen voor tests bestaat, staat onder `tests/`.

## Stappenplan

### Eerst uitvoeren

1. **Bestaande afspraken vastleggen.** Behoud de lokale `AGENTS.md` inclusief de secties over sandboxing, Git en reviews. Vul alleen de huidige grenzen aan (bijlage A). Bijlage B laat Claude dezelfde tekst lezen. Houd nog te besluiten wijzigingen in dit reviewdocument.
2. **`ChatTurn` losmaken van de controller.** Verplaats de dataclass naar `conversation/model.py` en pas de gebruikers van het type aan. Behoud de velden en het opslaan en teruglezen van bestaande beurten met hun bijlagen. Neem de importtest uit bijlage C mee en verwijder de twee opgeloste uitzonderingen voor store en attachmentservice in dezelfde wijziging.
3. **Foutafhandeling bij tools én uploads scheiden.** Introduceer `RunnerError` en domeinfouten voor attachments; behoud de betekenis van `InvalidCSV`, `CSVStorageFull` en `CSVWriteBusy`. Controleer alle gebruikers van deze fouten. Test via de uploadroute een ongeldige CSV (422), volle opslag (429), een bezette schrijver (503) en een falende inspector (503 met de bestaande melding). Test via de tool-lus dat een runnerfout de bestaande toolfout oplevert en dat er geen CSV wordt gepubliceerd. Verwijder daarna de drie opgeloste `tools.contract`-uitzonderingen uit de test.

### Bij de eerstvolgende wijziging aan het betrokken onderdeel

4. **Promptsamenstelling.** Geef de LLM-client de samengestelde instructies mee vanuit de conversatielaag. Vergelijk tekst-, voice- en interruptie-instructies en de klokcontext voor en na de wijziging. De uitzondering voor `llm_pool → prompts` kan dan weg.
5. **Toolregistratie.** Breng bij uitbreiding van de toolkeuze ook web search onder in de registratie per beurt. Behoud de bestaande zoekbudgetten, beschikbaarheid en bronvermelding. De controller gebruikt daarna uitsluitend het toolcontract en de laatste uitzondering voor `web_search` vervalt.

### Afzonderlijke ontwerpbesluiten

6. **Bestanden voor `run_python`.** Beschrijf autorisatie per beurt, alleen-lezen invoer, sandboxinspectie, uitvoerlimieten en publicatie bij voltooiing of afbreken. Vergelijk daarna de bestaande tools met een proefimplementatie op dezelfde taken: een CSV inspecteren, voorbeeldregels tonen en een correct downloadbaar bestand maken. Meet taakresultaat en wachttijd per model. Test ook afwijzing van een bestand uit een andere chat, ongeldige uitvoer en onderbroken opslag. Beslis op basis daarvan per tool over behoud of verwijdering. Beoordeel een automatische preview afzonderlijk.
7. **Runnerprotocol.** Dek de bestaande verbinding af met contracttests voor geldige en ongeldige berichten. Kies voor eventuele gedeelde code eerst een distributievorm. Acceptatie vereist dat beide diensten afzonderlijk vanuit hun installatieartefact starten en via de socket dezelfde berichten kunnen uitwisselen. Houd de importgrens uit bijlage C intact tot die keuze is gemaakt.

### Lagere prioriteit

8. **Routes, transcriptie en runnernamen.** Splits `main.py` per functioneel gebied wanneer een routewijziging daar aanleiding toe geeft. Behoud de eigenaar- en origin-checks per route. Verplaats transcriptie of hernoem runneronderdelen wanneer dat een concrete afhankelijkheid opruimt. Elk van deze wijzigingen kan afzonderlijk worden beoordeeld.

**Reikwijdte van de architectuurtest.** Bijlage C normaliseert absolute en relatieve Python-imports en vergelijkt de gevonden moduleparen met de bekende uitzonderingen. Ze controleert de laagvolgorde, de aangegeven verboden paren, de scheiding tussen app en runner en de imports van de controller uit `app.tools`. Op `c122336` zijn er zeven uitzonderingen: de zes moduleparen uit bevindingen 1–3 plus de concrete web-searchimport uit bevinding 4. Kleine voorbeelden toetsen elke importregel, inclusief de toegestane import van `ReplyTool`. Gedrag bij HTTP-fouten, autorisatie, installatie en modelkwaliteit vragen hun eigen tests.

## Bijlage A: aanvulling op de bestaande AGENTS.md

Voeg deze sectie toe aan de bestaande afspraken op dc2. Bij een latere architectuurwijziging kunnen de bijbehorende regels tegelijk met de code worden bijgewerkt.

```markdown
## Architecture

- `app/` runs the FastAPI backend. `runner/` is a separately installed service.
  The app client requests sandbox jobs over a Unix socket. Keep each side
  importable without installing the other service.
- `app/tools/contract.py` defines the reply-tool interface. Keep tool-specific
  errors at that interface. Preserve the HTTP response when a route calls the
  same attachment or runner operation directly.
- `app/attachments/` owns file storage and publication. Inspect untrusted file
  contents in a sandbox. Check ownership before making a file available to a
  turn or attaching generated output to a chat.
- `run_python` currently accepts code. CSV inspection and creation use their
  existing handlers. Changes to file access require a separate design.
```

## Bijlage B: CLAUDE.md

Een CLAUDE.md die AGENTS.md importeert, is de werkwijze die Claude Code zelf documenteert voor repositories die al een AGENTS.md hebben. Zo is er maar één echt instructiebestand.

```markdown
@AGENTS.md

<!-- Claude Code-specific additions go below this line. -->
```

- **Waarom de import.** Claude Code leest CLAUDE.md. Nieuwere versies lezen AGENTS.md zelf als er geen CLAUDE.md is, maar zodra er wel een CLAUDE.md staat, wint die en komt AGENTS.md alleen via de import binnen. De import werkt dus in elke versie en met elke instelling, en je kunt er Claude-specifieke regels onder zetten.
- **Gewone tekst.** De regel `@AGENTS.md` moet als gewone tekst in het bestand staan. In backticks of in een codeblok slaat Claude Code een import over.
- **Alternatief.** Een symlink `CLAUDE.md` → `AGENTS.md` werkt ook, als je nooit Claude-specifieke regels wilt toevoegen.
- **Codex** leest AGENTS.md rechtstreeks.

Bron: [Claude Code: How Claude remembers your project](https://code.claude.com/docs/en/memory).

## Bijlage C: tests/test\_architecture.py

Dit is de uitgangsversie voor `c122336`. Als de test samen met de verhuizing van `ChatTurn` landt, vervallen direct de twee uitzonderingen uit stap 2. De twee testmethoden zijn met `unittest discover` gecontroleerd op een kopie van de huidige app- en runnercode. De normale testsuite kan het bestand oppakken onder `tests/test_architecture.py`.

```python
"""Static import boundaries for the OmniChat app and runner."""
import ast
from importlib.util import resolve_name
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAYERS = ["app.main", "app.api", "app.conversation", "app.tools", "app.upstreams"]
FORBIDDEN = [
    ("app.upstreams", "app.prompts"),
    ("app.conversation.store", "app.conversation.controller"),
    ("app.attachments", "app.conversation.controller"),
    ("app.attachments", "app.tools"),
    ("runner", "app"),
    ("app", "runner"),
]

# Remove each pair when its dependency is removed.
KNOWN_EXCEPTIONS = {
    ("app.upstreams.runner.client", "app.tools.contract"),
    ("app.upstreams.llm_pool", "app.prompts"),
    ("app.conversation.store", "app.conversation.controller"),
    ("app.attachments.service", "app.conversation.controller"),
    ("app.attachments.service", "app.tools.contract"),
    ("app.attachments.inspection", "app.tools.contract"),
    ("app.conversation.controller", "app.tools.web_search"),
}


def within(name, prefix):
    return name == prefix or name.startswith(prefix + ".")


def layer(name):
    return next((i for i, prefix in enumerate(LAYERS) if within(name, prefix)), None)


def forbidden(source, target):
    if any(within(source, a) and within(target, b) for a, b in FORBIDDEN):
        return True
    if source == "app.conversation.controller" and within(target, "app.tools"):
        return target != "app.tools.contract"
    origin, destination = layer(source), layer(target)
    return origin is not None and destination is not None and destination < origin


def imports(code, package, modules):
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                candidate = f"{base}.{alias.name}"
                yield candidate if candidate in modules else base


class ArchitectureTest(unittest.TestCase):
    def test_import_examples(self):
        cases = [
            ("app.upstreams.client", "from app.conversation import store", True),
            ("app.upstreams.client", "from app import prompts", True),
            ("app.conversation.store", "from .controller import ChatTurn", True),
            ("app.attachments.service", "from app.conversation import controller", True),
            ("app.attachments.service", "from ..tools.contract import ToolError", True),
            ("runner.service", "import app.main", True),
            ("app.main", "from runner import launcher", True),
            ("app.conversation.controller", "from ..tools import web_search", True),
            ("app.conversation.controller", "from ..tools.contract import ReplyTool", False),
        ]
        modules = {"app.conversation.store", "app.conversation.controller", "app.prompts",
                   "app.tools.web_search", "runner.launcher"}
        for source, code, expected in cases:
            with self.subTest(source=source, code=code):
                target, = imports(code, source.rpartition(".")[0], modules)
                self.assertEqual(forbidden(source, target), expected)

    def test_repository_imports(self):
        paths = {}
        for top in ("app", "runner"):
            for path in (ROOT / top).rglob("*.py"):
                name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
                paths[name.removesuffix(".__init__")] = path

        found = set()
        for source, path in paths.items():
            package = source if path.name == "__init__.py" else source.rpartition(".")[0]
            for target in imports(path.read_text(encoding="utf-8"), package, paths):
                if forbidden(source, target):
                    found.add((source, target))
        self.assertSetEqual(found, KNOWN_EXCEPTIONS)
```
