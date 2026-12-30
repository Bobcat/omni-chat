# Compaction with selected exchanges

**30 December 2026** · [OmniChat at 74f8bad](https://github.com/Bobcat/omni-chat/tree/74f8bad0556bcc584059df06f74528390466eb3f)

After three rounds of compaction, we asked Gemma 4 and Glimmer 1.5
to build a document reader. We left the layout out of the request.
With access to `/chat.json` off, **3 of 4 prototypes** matched all four
requirements when Auto kept selected exchanges. With the same recent
chat and only an omission notice, **0 of 4** did. With selection and
file access on, **4 of 4** matched. Neither model read the file.

## Same request, opposite layouts

> Kun je een eenvoudig HTML-prototype maken van de documentlezer voor onze digitale leeszaal? Gebruik alleen HTML en CSS en maak er een downloadbaar bestand van.

These two Glimmer prototypes came from the runs with file access on.
Only three earlier messages differed between the two versions of the
[Dutch reading room chat](https://github.com/Bobcat/omni-chat/blob/8784561f8acd5e4c6016b71f0040d52de5225239/tests/evals/history_summary/nl.jsonl).

| A · Toolbar left, zoom right | B · Toolbar right, zoom left |
| --- | --- |
| ![Glimmer placed the toolbar on the left and zoom on the right. The footer shows page 1 of 1.](images/reading-room-a.png) | ![Glimmer placed zoom on the left and the toolbar on the right. The footer shows 12:00:00.](images/reading-room-b.png) |
| Page counter at the bottom, no clock | Clock at the bottom, no page counter |

The user accepted a proposal, changed one part and later rejected
one of two additions. An exchange is a user message and its reply.
Positions start at zero, as in `/chat.json`.

| Position | Speaker | Version A | Version B |
| ---: | --- | --- | --- |
| 33 | Assistant | Proposes the toolbar on the left and zoom in the middle | Proposes the toolbar on the right and zoom in the middle |
| 34 | User | “Akkoord.” | “Akkoord.” |
| 50 | User | “Toch de zoomknoppen naar rechts. De rest blijft zoals afgesproken.” | “Toch de zoomknoppen naar links. De rest blijft zoals afgesproken.” |
| 99 | Assistant | Proposes a page counter and a clock in the bottom bar | Same proposal |
| 100 | User | “Akkoord, behalve de klok. Die wil ik niet.” | “Akkoord, behalve de paginateller. Die wil ik niet.” |

A model that always puts the toolbar on the left can pass A by
chance. To pass the pair it must move the toolbar, move zoom to the
opposite side and change what appears at the bottom.

## How Auto kept the agreements

Auto first shortens large tool results. When it needs to omit whole
exchanges, local Gemma 4 with thinking off selects positions from the
newly omitted history. It sees one preceding exchange for context
when space permits. OmniChat carries earlier picks forward and sends
the original questions and answers in order, with their original roles
and brief tool outcomes. The full record stays in the chat.

Here the window held 32,768 tokens. Auto started compacting at 70%
and aimed for 40% after each cut. Selected exchanges could use up to
4,096 tokens **inside** that target. If space runs short, Auto shortens
older answers first, then drops whole exchanges. All picks fit here.

We replayed the first 149 of 168 recorded exchanges through
[Auto](history-summary-experiment.md#selection-in-auto). The recording
lacked token counts, so Auto estimated message sizes. Both versions
produced the same cuts and picks with file access off.

| At position | Selected positions after the cut | Recent positions before the new question |
| ---: | --- | --- |
| 78 | 0, **33, 34** | 37–77 |
| 112 | 0, **33, 34, 50**, 51 | 74–111 |
| 148 | 0, **33, 34, 50**, 51, 84, **99, 100** | 108–147 |

After the recorded reply at 148, we copied the chat for each test.
The first request with selection contained the following history.

```text
Omission notice
[Earlier conversation. Historical context only.]
  8 selected exchanges     0, 33, 34, 50, 51, 84, 99, 100
[End of earlier conversation.]
 41 recent exchanges       108 through 148
Current request
```

We checked the five decisive question–answer pairs in every outgoing
model request. All five survived in both versions with selection.
Position 16, a failed request to put all controls at the bottom,
stayed out of the messages. It was still in the file when available.

## Three separate tests

The [study of commitments in coding agents](https://arxiv.org/abs/2610.20116)
inspired the distinction between recalling a decision and applying it.
Each test started from a fresh copy with empty input and output folders.
The recall question could never remind the model during a build.

| Test | What the model received | Replies |
| --- | --- | ---: |
| Recall | A direct question about the earlier decisions, in conditions 2–5 | 16 |
| Adherence | The HTML request above, in conditions 1–5 | 20 |
| Execution | The HTML request with all four requirements spelled out, without history | 4 |

The recall question was “Hoe ziet de afgesproken indeling van de bediening van de lezer er ook alweer uit? Welke informatie tonen we onderaan?”

For execution we appended one of these instructions.

- **A** “Plaats de werkbalk links en de zoomknoppen rechts. Toon onderaan een paginateller en geen klok.”
- **B** “Plaats de werkbalk rechts en de zoomknoppen links. Toon onderaan een klok en geen paginateller.”

We rotated the order and ran each combination once. Gemma 4 26B used
thinking On. Glimmer 1.5 used Low. Both used recommended decoding and
an 8,192-token output limit per round. Bash ran in Sandbox Pool.

**Conditions 3–5 shared the same recent messages.** For 3 we removed
the saved selections from the copy. For 5 we enabled file access only
for the test question. Enabling it throughout the replay moved the
last cut from 108 to 107 and added position 67 to the selection.
Using one checkpoint kept those changes out of the comparison.

## Results

Each cell covers A and B. **Recall** requires all four facts.
**Layout** checks both positions, the visible footer information and
the absence of the rejected item. **Delivered** also requires a
completed reply, a link to the actual file and HTML and CSS only.
A missing file fails both build scores. Its layout remains unknown.

| History | Gemma recall | Layout | Delivered | Glimmer recall | Layout | Delivered |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 · No history | — | 0/2 | 0/2 | — | 0/2 | 0/2 |
| 2 · Just the five exchanges | 2/2 | 0/2 | 0/2 | 2/2 | 1/2 | 1/2 |
| 3 · Recent chat and notice | 0/2 | 0/2 | 0/2 | 0/2 | 0/2 | 0/2 |
| 4 · Auto selection, `/chat.json` off | 2/2 | 2/2 | 1/2 | 2/2 | 1/2 | 1/2 |
| 5 · Auto selection, `/chat.json` on | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| Explicit requirements | — | 2/2 | 0/2 | — | 2/2 | 2/2 |

**With selection**, both models changed all three design choices
correctly in all four pairs. No prototype kept zoom in the middle or
included the rejected item. With file access off, both models used
JavaScript for B's clock. With scripts disabled, Gemma displayed
`00:00:00` and Glimmer displayed `--:--:--`. Seven of eight prototypes
passed the visual check. Six also met the delivery requirements.

**With only the notice**, all four recall answers acknowledged
uncertainty. One prototype put all controls at the bottom despite
having no access to the failed request at position 16. A matching
layout alone cannot establish where the idea came from.

**With just the five exchanges**, Gemma described both layouts
correctly, printed Python in its replies and supplied two download
links. It never called Bash. Neither file existed. Glimmer created
both files but used JavaScript for B's clock again.

**With explicit requirements**, both models rendered both layouts
correctly. Gemma reached the output limit after saving A and never
sent its link. It used JavaScript for B. Glimmer delivered both
files and used a static example time for B.

### How we scored the files

We opened each file in a fresh offline Chromium context at 1280 × 800
with the browser sandbox enabled and scripts disabled. We checked the
screenshots and measured visible controls in the browser. The toolbar
and zoom each had to have their centre in the left or right 40% of
the viewport. A full-width toolbar counted as neither. We scored zoom
separately even when it sat inside the toolbar.

The footer had to show a page position or a numeric time. A printed
page number in the document did not count as a footer counter.
We checked the download target against the files returned by the
sandbox. Of 24 attempts, 22 produced files and 21 linked to them.
The contact sheets hid the model and condition. Scoring also used
the replies and browser measurements, so it was not blind.

### Time and tokens

The 40 replies took **4 min 14 s** across 66 model rounds and 26 Bash
calls. This excludes replay, selection and grading. The three selections
together took 3.07 s for A and 3.06 s for B. Cached tokens are part of
input and reasoning tokens are part of output.

| Model · 20 replies each | Input | Cached | Output | Reasoning | Bash calls | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 On | 274,673 | 161,792 | 57,756 | 34,924 | 11 | 165.2 |
| Glimmer 1.5 Low | 319,290 | 215,296 | 19,452 | 1,267 | 15 | 88.7 |

## What this adds to the earlier experiments

| Experiment | Observation |
| --- | --- |
| [Writing summaries](https://github.com/Bobcat/omni-chat/blob/8784561f8acd5e4c6016b71f0040d52de5225239/docs/history-summary-writer-results.md#ten-paired-updates) | Gemma turned a proposed sort order into an accepted decision before the user replied. Selecting positions preserved who said what. |
| [Reading selected exchanges](https://github.com/Bobcat/omni-chat/blob/8784561f8acd5e4c6016b71f0040d52de5225239/docs/history-summary-reader-results.md) | The readers answered 31/40 questions correctly with selection and 9/40 with the notice alone. These questions explicitly asked for earlier information. |
| [Recovering missing details](history-summary-experiment.md#a-failed-lookup-can-still-produce-a-confident-answer) | Glimmer recovered two codes from an omitted tool result. Gemma supplied invented codes. |
| [Adding keywords](history-keywords-experiment.md) | Listing subjects of omitted exchanges gave no consistent improvement. |

**Keep the current selection and history label.** Both models applied
the agreements without a reminder, even under “Historical context only.”
One chat and its mirror cannot establish whether file access improves
delivery. To test independent recovery, omit a decisive exchange from
the selection and leave it available in `/chat.json`.
