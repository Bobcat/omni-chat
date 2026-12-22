# OmniChat-backendstructuur en architectuur

De [werkafspraken](../../AGENTS.md) beschrijven de grenzen tussen de backendpakketten.

| Bevinding | Huidige stand |
| --- | --- |
| 1. Fouttypes | Afgerond. De Sandbox Pool-client heeft eigen fouttypes. |
| 2. `ChatTurn` | Afgerond. Het type staat in `app/conversation/model.py`. |
| 3. Promptopbouw | Afgerond. De conversatielaag stelt de instructies samen. |
| 4. Registratie van tools | Afgerond. `tool_selection.py` stelt de toolset samen. De controller gebruikt het toolcontract. |
| 5. Splitsen van routes | Open. De routes staan in `app/main.py`. |
| 7. Sandboxprotocol | De client in `app/upstreams/sandbox/` volgt het [Unix-socketprotocol van Sandbox Pool](https://github.com/Bobcat/sandbox-pool/blob/main/docs/local-pool.md). |
| 8. Sandboxprofielen | Profielen en sandboxbeheer staan in [Sandbox Pool](https://github.com/Bobcat/sandbox-pool). |

`run_python` en `bash` werken per aanroep in een nieuwe sandbox. Tijdelijke bestanden verdwijnen na afloop.

[`AGENTS.md`](../../AGENTS.md), [`CLAUDE.md`](../../CLAUDE.md) en
[`tests/test_architecture.py`](../../tests/test_architecture.py) staan onder versiebeheer.
