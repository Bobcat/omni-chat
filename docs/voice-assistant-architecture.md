# Lokale chatassistent met tekst en spraak

OmniChat wordt een lokale chatassistent voor vragen, uitleg, ideeën uitwerken en tekst herzien. In één gesprek kan de gebruiker typen of praten en de antwoorden lezen of laten voorlezen. Gemma 4 26B formuleert het antwoord. Tijdens live spraak bepaalt een turnmodule wanneer de assistent wacht, antwoordt, hervat of de beurt afstaat. Een timing-LLM kan daarbij adviseren. De gesprekscontroller voert de acties uit en houdt de microfoon ook tijdens het antwoord open.

## Onderdelen

Eén FastAPI-backend serveert de pagina op `/` vanuit `static/index.html` en levert de JavaScript- en CSS-bestanden uit `static/`. Dezelfde backend houdt de gesprekshistorie bij, ontvangt getypte berichten via zijn API en gebruikt een WebSocket voor live audio en afspeelstatus. [Webserver van Omni Translate](../../omni-translate-app/app/main.py)

```mermaid
flowchart LR
    subgraph Backend["FastAPI-backend"]
        C["Gesprekscontroller"] <-->|"PCM, ASR-taken en transcript"| ASR["realtime-asr-engine"]
        C <-->|"Events en beurtacties"| Turn["realtime-turn-engine"]
    end
    Mic["Microfoon in browser"] -->|"PCM via WebSocket"| C
    Chat["Chatpagina uit static/"] <-->|"Tekstinvoer en antwoordtekst"| C
    C <-->|"Audio, pauze en afspeelstatus"| Player["Audiospeler in browser"]
    C <-->|"ASR-taken en resultaten"| ASRPool["asr-pool"]
    C <-->|"Events en timingadvies"| Timing["Timingmodel via llm-pool"]
    C <-->|"Gesprek en antwoordtekst"| Gemma["Gemma 4 26B via llm-pool"]
    C <-->|"Tekst en PCM"| TTS["tts-pool"]
```

Omni Translate heeft al PCM over WebSocket, het event `vad_state` en een terugmelding wanneer TTS-audio is uitgespeeld. Die lopen via `app/runtime.py` en `app/voice/tts_delivery.py`. De chatbackend kan die audio-opbouw overnemen. `realtime-asr-engine` blijft ASR-taken plannen en levert transcriptrevisies met voorlopige en bevestigde tekst. [realtime-asr-engine](https://github.com/Bobcat/realtime-asr-engine)

De controller stuurt tekstcontext naar Gemma via `POST /v1/responses` en streamt de antwoordtekst naar de chat. Bij gesproken uitvoer stuurt hij korte, spreekbare delen van diezelfde tekst naar `tts-pool` voor afspelen. [llm-pool](https://github.com/Bobcat/llm-pool) · [tts-pool](https://github.com/Bobcat/tts-pool)

In de eerste proef krijgt Gemma de transcriptie en gesprekshistorie. Om ook de intonatie van de gebruiker mee te laten wegen, moet de controller een apart signaal uit de microfoonaudio doorgeven. VoxCPM2 en NanoVLLM-VoxCPM accepteren al `voice.instructions`, bijvoorbeeld om het antwoord rustig uit te spreken.

## Voorgestelde broncodeboom

```text
.
├── app/
│   ├── main.py                        # FastAPI, statische pagina, HTTP en WebSocket
│   ├── conversation.py                # Chatgeschiedenis, ASR-runner en uitvoering van beurtacties
│   ├── realtime_turn_engine.py        # Beurtstatus, timingregels en beurtacties
│   └── upstreams/
│       ├── asr_pool.py                # ASR-taken indienen en resultaten ontvangen
│       ├── llm_pool.py                # Antwoordtekst streamen en timingadvies vragen
│       └── tts_pool.py                # Spraaksynthese en PCM-stream via gRPC
├── static/
│   ├── index.html                     # Gedeelde chatpagina voor desktop en telefoon
│   ├── app.css                        # Responsieve opmaak van gesprek en bediening
│   ├── foundation/
│   │   └── spa-foundation/            # Gebruikte basisstijlen
│   └── src/
│       ├── app.js                     # Chatworkflow initialiseren
│       ├── api-client.js              # HTTP- en WebSocket-berichten met de backend
│       └── workflows/
│           └── chat/
│               ├── index.js           # Tekstinvoer, chatweergave en spraakknop
│               ├── audio-capture.js   # Microfoon openen en PCM aanleveren
│               └── audio-playback.js  # Audio afspelen, stoppen en afspeelstatus teruggeven
├── tests/
│   └── test_realtime_turn_engine.py   # Beurtacties en late beslissingen testen met events
└── pyproject.toml                     # Python-afhankelijkheden, waaronder realtime-asr-engine
```

Een getypt bericht gaat van `static/src/workflows/chat/index.js` via `api-client.js` en `app/main.py` naar `app/conversation.py`. Die voegt de chatgeschiedenis toe en roept via `llm_pool.py` het antwoordmodel aan.

Bij spraak komt PCM via dezelfde backend binnen. `conversation.py` voert de taken van de ASR-runner uit via `asr_pool.py` en geeft de spraakobservaties, timers en afspeelstatus door aan `realtime_turn_engine.py`. Bij een antwoordactie vraagt `conversation.py` antwoordtekst op via `llm_pool.py`. In de spraakstand stuurt `conversation.py` de tekst via `tts_pool.py` naar `tts-pool` en levert hij de PCM aan `audio-playback.js`.

## Tekst en spraak in hetzelfde gesprek

De eerste pagina heeft een uitvoervak voor het gesprek, een invoervak met **Verstuur** en één knop **Start spraakgesprek**. Versturen sluit een getypte beurt direct af. Bij spraak voegt de controller het definitieve transcript toe zodra de beurtgrens vaststaat. Beide verschijnen in hetzelfde uitvoervak en komen in dezelfde gesprekshistorie terecht.

De spraakknop schakelt voor de eerste proef de microfoon en gesproken antwoorden samen in. Tijdens het gesprek kun je blijven typen en lezen. Met **Stop spraakgesprek** sluit de browser de microfoon en stopt het afspelen. Je kunt daarna getypt doorgaan in dezelfde chat.

## LLM Workbench als basis voor de eerste interface

Workbench registreert `#chat` bij de LLM Pool-plugin. `static/app.js` laadt via het pluginregister `createChatView()` uit `static/src/workflows/chat/index.js`. Die view bouwt het uitvoervak en de composer op, laadt de beschikbare modellen en houdt de beurten in een JavaScript-array. De modelkeuze en decode-instellingen staan apart in `localStorage`. [Registratie](../../llm-workbench/app/plugins.py) · [Chatscherm](../../llm-workbench/static/src/workflows/chat/index.js)

Bij **Verstuur** verschijnt de gebruikersbeurt meteen en wordt de invoer tijdelijk geblokkeerd. `runChatPrompt()` plaatst de historie en instellingen bij `POST /api/chat/run`. De backend maakt voor een multi-turn model `messages` aan en stuurt die met `stream: false` naar `llm-pool` via `/v1/responses`. Workbench zet de volledige JSON-respons daarna als antwoord in de chat. Bij een fout krijgt de gebruiker de concepttekst en bijlagen terug. [Browserclient](../../llm-workbench/static/src/plugins/llm-pool/api.js) · [Chatroute](../../llm-workbench/app/prompt_testing/chat.py) · [Poolclient](../../llm-workbench/app/prompt_testing/pool_client.py)

Voor OmniChat nemen we het uitvoervak met gebruikers- en assistentberichten, het invoervak en de statusmelding als uitgangspunt. De Workbench-composer stuurt met Enter, maakt een nieuwe regel met Shift+Enter en respecteert lopende tekeninvoer. De bestaande Markdown-weergave gebruikt `markdown-it` en DOMPurify. Deze gedragingen passen in OmniChats eigen `static/src/workflows/chat/index.js`, met de start-stopknop voor spraak erbij. [Chatbediening](../../llm-workbench/static/src/workflows/chat/index.js) · [Chatstijl](../../llm-workbench/static/css/workflows/chat.css)

OmniChats `app/conversation.py` beheert de historie voor zowel getypte als gesproken beurten. De browser stuurt de nieuwe tekst met het gespreks-ID. De backend haalt de antwoordtekst als stream op bij `llm-pool`. De view werkt één antwoordbericht bij met de tekstfragmenten. In de spraakstand gebruikt dezelfde backendstream de spreekbare delen voor TTS, zodat tekst en audio bij hetzelfde antwoord horen. [Tekststream van llm-pool](../../llm-pool/README.md#inference-example)

## App-skelet voor desktop en mobiel

Omni Translate serveert op `/` een aparte mobiele pagina of desktopinterface. De desktopinterface gebruikt `spa-foundation`, net als LLM Workbench. De mobiele pagina heeft eigen browsermodules en een schermvullende indeling. [Omni Translate](../../omni-translate-app/README.md) · [Workbench-shell](../../llm-workbench/static/app.js)

OmniChat serveert één responsieve chatpagina op desktop en telefoon. `static/index.html` laadt de gebruikte basisstijlen uit `spa-foundation`. `static/src/app.js` start de chatworkflow en `api-client.js` verbindt die met een lokaal gesprek op de FastAPI-backend. De gesprekslog scrollt binnen de beschikbare schermhoogte. Het invoervak, **Verstuur** en de spraakknop staan samen onderaan en blijven bereikbaar als het schermtoetsenbord openstaat. [Mobiele app-indeling van Omni Translate](../../omni-translate-app/static/styles/shell.css)

## Wie heeft de beurt

Voorstel voor de eerste proef is één `realtime-turn-engine` per spraaksessie, als Python-module binnen de FastAPI-backend. De ASR-engine levert spraakobservaties en transcriptrevisies. De turnmodule beheert wie de beurt heeft en legt het eindpunt van de gebruikersbeurt op de audiotijdlijn vast. Een ASR-segment kan al bevestigd zijn terwijl die beurt nog openstaat. De gesprekscontroller voert de acties uit en beheert de context, modelstreams en afspeelbuffer.

De module krijgt events met tijdstempels voor spraakovergangen, verstreken stilte en afspeelstatus. Dezelfde eventreeks kan met vaste regels en met een timing-LLM worden afgespeeld. Smart Turn kan later uit recente audio inschatten of de gebruiker klaar is. Bij Hugging Face beheert een aparte tracker ook dan de beurtstatus en het heropenen van de beurt. [Smart Turn en turn tracker](https://github.com/huggingface/speech-to-speech#smart-turn-endpointing)

| Actie | Wat de controller doet |
| --- | --- |
| `wait` | Houdt de microfoon open en geeft het volgende relevante event door. |
| `start_answer` | Start Gemma zodra ASR de tekst tot de gekozen beurtgrens heeft verwerkt. |
| `resume` | Hervat het gepauzeerde antwoord op dezelfde afspeelpositie. |
| `yield` | Annuleert het actieve antwoord en leegt de afspeelbuffer. |

De turnmodule geeft één timingaanvraag tegelijk af per sessie en koppelt die aan de versie van de beurtstatus. De controller voert de eventuele modelaanroep uit en geeft het advies terug. De module accepteert het advies zolang de versie actueel is en de actie bij de toestand past. Als de gebruiker intussen verder praat, kan een eerder advies om al te antwoorden vervallen. De audio-opname loopt door.

## Onderbreken en context bewaren

Bij nieuwe spraak tijdens een antwoord vraagt de turnmodule direct om pauze. Op basis van de timingbeslissing vraagt de module daarna om hervatten of afbreken. Bij afbreken maakt de controller het antwoord ongeldig op basis van zijn ID, leegt hij de afspeelbuffer en annuleert hij de lopende LLM- en TTS-streams. De speler verwerpt late audio van dat antwoord.

Als de gebruiker tijdens een antwoord een getypt bericht verstuurt, breekt de controller de lopende reactie af en begint hij de nieuwe beurt. De controller bewaart van een afgebroken antwoord de tekst die al was getoond of afgespeeld en markeert het bericht als afgebroken. Gemma krijgt die tekst en de eerdere gebruikersbeurten mee als context. Voor de eerste proef bevestigt de speler TTS per volledig afgespeeld fragment. Bij een onderbreking midden in een fragment kan gesproken tekst daardoor buiten de context vallen als die ook nog niet in de chat is getoond.

## Vergelijkbare systemen

- **ChatGPT Voice (OpenAI)** gebruikte voor Standard Voice spraakherkenning, een tekstmodel en spraaksynthese. GPT-Live verwerkt spraak rechtstreeks, met het tempo en de intonatie die daarin hoorbaar zijn. Het model kan tegelijk luisteren en spreken. Zoeken en redeneren kunnen ondertussen naar een apart model. Voor de chatweergave zet de applicatieserver de doorlopende spraak om in tekstberichten waarvan het nieuwste nog kan wijzigen. [Standard Voice](https://help.openai.com/en/articles/20001638-retiring-advanced-and-standard-voice-in-chatgpt) · [Engineeringartikel over GPT-Live](https://openai.com/index/continuous-voice-interaction-with-gpt-live/)
- **Claude Voice (Anthropic)** luistert in handsfreemodus door, reageert op natuurlijke pauzes en stopt als de gebruiker weer begint te spreken. De gebruiker kan Haiku, Sonnet of Opus als antwoordmodel kiezen. De productpublicaties laten open welke ASR-, TTS- en timingtechniek de app gebruikt. Het Claude Cookbook toont een voorbeeld voor een eigen assistent met ElevenLabs voor ASR en TTS en Claude voor de antwoordtekst. [Voice mode in Claude](https://claude.com/resources/articles/think-through-hard-problems-in-voice-mode) · [Handsfree en onderbreken](https://support.claude.com/en/articles/11101966-use-voice-mode) · [Claude Cookbook](https://platform.claude.com/cookbook/third-party-elevenlabs-low-latency-stt-claude-tts)
- **OpenAI Realtime API** geeft met `semantic_vad` meer ruimte voor een pauze als de woorden op een onafgemaakte gedachte wijzen. Dat is een referentie voor de proef met ASR-preview. Bij een onderbreking via WebSocket meldt de client met `conversation.item.truncate` hoeveel audio is afgespeeld. De gesprekscontext wordt daar afgekapt. [Semantic VAD](https://developers.openai.com/api/docs/guides/realtime-vad#semantic-vad) · [Onderbreken en afkappen](https://developers.openai.com/api/docs/guides/realtime-conversations#interruption-and-truncation)
- **Hugging Face Speech to Speech** koppelt losse VAD-, ASR-, LLM- en TTS-backends. Smart Turn v3.2 beoordeelt uit audio of de gebruiker klaar is en kan verwerking starten terwijl de beurt nog heropenbaar is. Bij een mogelijke onderbreking verlaagt de browser het afspeelvolume. Bij bevestigde spraak annuleert de server standaard het antwoord en leegt de client de afspeelbuffer. Generatienummers houden late uitvoer van afgebroken antwoorden tegen. Via WebSocket meldt de browser de afgespeelde duur terug voor de gesprekshistorie. [Smart Turn](https://github.com/huggingface/speech-to-speech#smart-turn-endpointing) · [Barge-in en annulering](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#interruption-handling) · [Browserdemo en afspeelcontrole](https://github.com/huggingface/speech-to-speech/blob/main/demo/README.md#faster-interruptions)

  De Realtime Engine koppelt een WebSocket- of WebRTC-client per sessie aan een `PipelineUnit` met eigen wachtrijen, beurtstatus en annulering. `RealtimeService` verwerkt de audio en bevestigt de ASR-revisie in de gesprekshistorie voordat hij de LLM aanroept. De interface kan zowel voorlopige als definitieve transcripttekst terugsturen. In onze opzet beheert de chatbackend de verbinding en gebruikt hij `realtime-asr-engine` en de gesprekscontroller. [Architectuur en berichten](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#realtime-engine----high-level-architecture)

  De client registreert functies zoals `web_search` en geeft ze aan het antwoordmodel. Kiest het model zo’n functie, dan voert de client die uit en voegt hij het resultaat aan de gesprekscontext toe. Als de uitkomst moet worden uitgesproken, vraagt de client een vervolgantwoord. De browserdemo gebruikt Serper voor webzoeken en kan een camerabeeld aan een model met vision doorgeven. [Toolprotocol](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#tool-calling-design) · [Tools in de browserdemo](https://github.com/huggingface/speech-to-speech/blob/main/demo/README.md#tools)

  Als een toolresultaat tijdens een nieuwe gebruikersbeurt binnenkomt, geeft de Python-client het meteen door en wacht hij met een aparte gesproken vervolgbeurt totdat de gebruikersbeurt is bevestigd. Een voltooid antwoord dat het resultaat al gebruikte, onderdrukt die vervolgbeurt. De engine en client herkennen het resultaat aan de `call_id`. [Afhandeling van late toolresultaten](https://github.com/huggingface/speech-to-speech/blob/main/src/speech_to_speech/api/openai_realtime/README.md#packaged-python-client-tools)

  Het Open WebUI-voorbeeld van Hugging Face combineert een gewone tekstchat met een live spraakgesprek. Je kunt tijdens de open verbinding een getypt bericht sturen. Het volgende gesproken antwoord gebruikt de bijgewerkte chatcontext. [Open WebUI-proef](https://github.com/huggingface/speech-to-speech/blob/main/demo/openwebui/README.md#same-call-smoke-test)
- **LiveKit Agents** behandelt het einde van de gebruikersbeurt en een onderbreking tijdens het antwoord apart. Het kan hervatten na een valse interruptie. Een adaptieve detector gebruikt audio om overlap zoals ‘hm-hm’ van een echte onderbreking te onderscheiden. Dat is een referentie voor de proef met pauzeren en hervatten. [Beurtwisseling en onderbrekingen](https://docs.livekit.io/agents/logic/turns/) · [Adaptieve detector](https://docs.livekit.io/agents/logic/turns/adaptive-interruption-handling/)
- **Pipecat** geeft interrupties voorrang boven wachtende tekst en audio. Gebruik die eigenschap ook voor de stopactie naar de browser. [Pipecat Frames](https://github.com/pipecat-ai/docs/blob/main/api-reference/server/frames/overview.mdx)
- **Twilio Media Streams** kan bij telefonie de afspeelbuffer wissen met `clear`. Ook gewiste audio kan een `mark`-bevestiging geven. Een telefoonadapter moet daarom zelf bijhouden welke fragmenten door een stopactie zijn vervallen. [Twilio WebSocket-berichten](https://www.twilio.com/docs/voice/media-streams/websocket-messages#send-a-mark-message)
- **Moshi** is een voorbeeld van een full-duplex speech-to-speech-model. Het model verwerkt de spraak van gebruiker en assistent als parallelle audiostromen. [Moshi-paper](https://arxiv.org/abs/2410.00037)

## Starten op dc1

Na installatie van de app en de virtuele omgeving start je OmniChat met Uvicorn vanuit de checkout.

```bash
cd ~/projects/omni-chat
source .venv/bin/activate
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8016
```

OmniChat gebruikt poort 8016. Die was bij de keuze vrij op dc1 en dc2. De worktrees van `translation-services` gebruiken `8030 + 100*n` voor de service en `8012 + 100*n` voor Workbench, met `n` van 1 t/m 9. [Poorttoewijzing in het worktree-script](../../translation-services/deploy/worktrees/add.sh)

Voeg op de Cloudflare-tunnel van dc1 een route toe met `http://127.0.0.1:8016` als service-URL. Open op de telefoon de HTTPS-hostnaam van die route. [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/#publish-an-application)

Dc1 haalt de app op via GitHub. Werk de checkout bij met `git pull --ff-only` en herstart daarna Uvicorn. [OmniChat op GitHub](https://github.com/Bobcat/omni-chat)

## Eerste proef

1. **Dezelfde events, twee beslissers.** Speel eventreeksen met een denkpauze, een kort luistersignaal en een echte onderbreking af tegen vaste regels en tegen de timing-LLM. Laat beslissingen opzettelijk laat binnenkomen en controleer of de turnmodule ze verwerpt.
2. **Live in de browser.** Begin met een headset. Test daarna luidsprekers met echo-onderdrukking. Het huidige capture-pad van Omni Translate vraagt `echoCancellation: false` aan. Controleer of hervatten op dezelfde plek werkt, of late audio na afbreken stil blijft en of Gemma voortbouwt op wat de gebruiker hoorde. Typ een open vraag met de spraakstand uit. Start het spraakgesprek en vraag hardop om een kortere uitleg. Stop het spraakgesprek en ga getypt verder. Controleer dat de assistent in beide richtingen voortbouwt op dezelfde gesprekshistorie. Herhaal het wisselen tussen typen en praten op een telefoon. Controleer of de invoer en de knoppen met het schermtoetsenbord open bereikbaar blijven.
3. **Daarna meer context voor timing.** ‘Hm-hm’ en ‘stop’ kunnen bij gelijke duur dezelfde events opleveren. Gebruik zulke gevallen om te toetsen hoeveel een ASR-preview toevoegt. Actief inhaken terwijl de gebruiker nog praat is een vervolgstap.

Meet de tijd van spraakeinde tot eerste hoorbare antwoordaudio, van spraakstart tijdens afspelen tot stilte van de assistent en van een kort luistersignaal tot hervatten van het antwoord. Tel onterechte onderbrekingen en te vroege antwoorden. Meet ook de wachttijd van de timingaanvraag terwijl Gemma genereert. Die meting helpt bepalen welk timingmodel op je bestaande pool past.
