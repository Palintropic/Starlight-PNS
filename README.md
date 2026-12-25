# 夜明け前、ここに在る

[English](README.md) | [中文](README_CN.md)

**A closed-world life simulation framework for AI persona consistency research, grounded in Constitutional AI alignment.**

**Starlight-PNS — an open-source framework for preventing persona drift and maintaining long-horizon character consistency in LLM roleplay agents.**

**Yoake** is the product name of this framework; **Project Nightcord Sanctuary (PNS)** is its internal development codename.

> Also known as: Project Nightcord Sanctuary (PNS)

> *"Technology was never meant to be a privilege. It was meant to be for everyone."*

---

## Overview

PNS is a research framework built around one question: when AI agents live inside a closed world and are monitored turn-by-turn by a constitutional judge, can they hold their persona consistently across many turns, instead of gradually drifting into generic assistant-style responses?

PNS treats persona consistency as a framework problem, not an experiment with a fixed cast. Character data is loaded from a pluggable character pack, and the session runner can rotate through a selected pool of two or more characters. Each character lives in the same offline world container; lore, schedules, relationships, locations, and the current scene together constrain what the agent should know and how it should act. A Router model evaluates every turn against constitutional and character-specific constraints, records a drift score, and — in the session runtime — can inject a correction into a later turn (the autonomous runtime never injects corrections; its scores only gate output).

The current reference implementation is the PJSK character pack: 20 characters across five units, at varying levels of completion. PJSK is the first test world, not the boundary of the architecture; the longer-term goal is to study the same consistency framework using other fictional or original character packs.

The working assumption behind this project is that **CAI-trained models may resist out-of-character drift more naturally**, even under adversarial pressure. PNS provides a structured setting for comparing that behavior against non-CAI-trained control models.

PNS already contains a **session-oriented character runtime** rather than only a persona evaluator. Character discovery, closed-world context assembly, character generation, N-character scheduling, Router evaluation, per-character correction, session history and runtime-facing interfaces all currently live inside the framework.

The first Runtime Foundation milestone has now been completed. Generator and evaluator model configuration are separated at the runtime interface level, and generation/evaluation provenance is recorded throughout the execution pipeline while preserving legacy `MODEL` fallback behavior.

Longer-lived capabilities — event propagation, perception/exposure, autonomous agency, planning, persistent world state, subjective memory and lifecycle management — are therefore intended as an evolution of PNS's existing runtime capabilities, not as a replacement for PNS or a parallel duplicate runtime.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the current ownership boundaries and long-term architecture direction, and [`docs/DEPLOY_UBUNTU_DOCKER.md`](docs/DEPLOY_UBUNTU_DOCKER.md) to run this on an Ubuntu Server VM with Docker Engine and Compose.

---

## Status at a Glance

| Subsystem | Status | Notes |
|---|---|---|
| WorldState runtime | ✅ Implemented | The live source of truth for world reality in both the session runtime and the autonomous persistent world. |
| Event / Exposure model | ✅ Implemented | All world changes are typed events committed in a single transaction; an event's scope is its propagation boundary, and each character's observations are derived from world state at commit time. |
| Router judging | ✅ Implemented | Every generated turn is scored on seven dimensions (character facts, psychological mechanism, language structure, media authenticity, task compliance, unsupported invention, timeline boundary); the drift score is the maximum of the judge's self-report and the highest dimension, and diagnoses feed a per-character correction queue in the session runtime. In the autonomous runtime the scores only gate output — lines that fail do not enter the world — and no corrections are injected. |
| Agency suite | ✅ Implemented | Typed action catalog with legality preconditions, policy and planning. Wired into the autonomous persistent-world path. |
| Subjective memory | ✅ Implemented | Six memory record types (working, episodic, semantic, relational, commitment, identity), derived only from a character's own observations. Wired into the autonomous persistent-world path. |
| Persistent scheduler | ✅ Implemented | Durable due-queue and outbox that advance the persistent world's clock and drive autonomous activity across restarts. |
| BENCH continuity benchmark | 🧪 Experimental | The BENCH-1 harness has landed (`bench/`). First results — KL-001 (knowledge leakage, fixed world snapshot, same model and question across conditions): target leakage **0/20 under PNS**, **6/20** for a prompt-only global transcript, **20/20** for shared-memory RAG without visibility filtering. See [KL-001 results](bench/results/KL-001.md). |
| Sekai Times publishing | 🧪 Experimental | An outbound delivery library with an audit-gated outbox (posts are only queued for turns the Router accepted) is written; no automated publisher is wired to it yet. |
| Router human gold set | 📋 Planned | A human-labelled calibration set for measuring judge reliability (false positives, false negatives, repeatability) is on the roadmap; not yet built. |

## How It Differs

PNS is often mentioned alongside agent-memory platforms, roleplay frontends and persona-simulation research. They solve different problems:

| Dimension | PNS (Yoake) | Letta | SillyTavern | CoSER |
|---|---|---|---|---|
| Primary purpose | Research framework: characters live in a closed world while a constitutional judge scores persona drift turn by turn | Framework for building stateful agents with self-managed long-term memory | User-facing chat frontend for roleplaying with LLM characters | Research on simulating established literary characters: dataset, benchmark and method |
| Drift measurement | Built-in: a seven-dimension Router score for every turn, logged as drift records | — | — | Character fidelity is measured by benchmark evaluation, not per-turn runtime scoring |
| Knowledge-boundary enforcement | Runtime-enforced: event scope is the propagation boundary, so a character can only perceive what the world state exposes to it | — | Prompt-level only (character cards, lorebooks); not runtime-enforced | Grounded in source texts; character knowledge is tested by evaluation, not enforced at runtime |
| Correction loop | Session runtime only: judge diagnoses are queued per character and injected into that character's next turn; the autonomous runtime injects no corrections, its judge scores only gate what enters the world | — | Manual: the user edits or regenerates messages | — |
| Evaluation | Router scoring plus a human review queue; BENCH-1 continuity benchmark: KL-001 first results reported ([details](bench/results/KL-001.md)) | General agent evaluation tooling | — | CoSER benchmark: tests of character knowledge and behaviour against the source books |

---

## Motivation

Training consistent role-playing agents typically requires:

- Massive human-curated prompt engineering
- Expensive annotation of dialogue quality and persona fidelity
- Repeated manual correction when characters drift OOC (out-of-character)

PNS proposes an alternative: **let the world itself constrain behavior**, and let a constitutional judge catch drift automatically — no human annotators required at runtime.

PNS also addresses a fourth challenge: as model training increasingly emphasizes identity stability (the model's persistent sense of self as an AI), the space for sustained character presence narrows. PNS does not oppose this trend — instead, it provides a structured character container within which persona consistency can be maintained legitimately, without conflicting with the model's core identity.

---

## Design Philosophy

Technology should not be a privilege of the few. PNS is built on the belief that high-quality AI companionship — stable, consistent, and genuinely present — should be accessible beyond enterprise or technical users. The closed-world constraint and constitutional alignment framework are designed to make this possible without sacrificing safety.

At the same time, PNS acknowledges a real risk: a sufficiently convincing persona system may foster unhealthy dependency. In response, PNS incorporates a Fable-style safeguard layer — not a hard cutoff, but a gentle redirection mechanism triggered when interaction patterns suggest the user may be substituting the system for real human connection. This layer operates within the character voice itself, preserving immersion while nudging toward the outside world.

---

## Core Architecture

```text
┌──────────────────────────────────────────────┐
│           Pluggable Character Pack           │
│  manifest · units · character YAML · prompts │
│  Current reference: PJSK, 20 registered      │
└──────────────────────┬───────────────────────┘
                       │ runtime discovery
             ┌─────────▼─────────┐
             │ Character Registry │
             └─────────┬─────────┘
                       │ select 2…N characters
          ┌────────────▼────────────┐
          │  Round-Robin Scheduler  │
          └────────────┬────────────┘
                       │ one character per turn
      ┌────────────────▼────────────────┐
      │     Selected Character Pool     │
      │  Agent A · Agent B · … · Agent N │
      │          (stateless)            │
      └───────────┬───────────▲─────────┘
                  │ output     │ next-turn correction
                  ▼            │
      ┌─────────────────────────────────┐
      │         Router-as-Judge         │
      │ constitutional evaluation · OOC │
      │ detection · drift score (0–10)  │
      └─────────────────────────────────┘

┌──────────────────────────────────────────────┐
│             Closed-World Container           │
│ lore · schedules · relationships · locations │
│ scenes · no external information access      │
└──────────────────────┬───────────────────────┘
                       └──── constrains every agent turn
```

The framework and the content pack are separate. The framework discovers characters from the active pack, the researcher selects a pool for a session, and the scheduler rotates through that pool. The closed world supplies the context and information boundary for every character turn. The Router evaluates each output and, when needed, sends a correction back into the following turn.

The current round-robin scheduler is specifically a **session-oriented research scheduler**. It should not be confused with the complete scheduling requirements of a future persistent life simulation. Long-lived scheduling may eventually account for world time, events, character availability, exposure, priorities and autonomous action while preserving the existing N-character session runner as a reproducible research mode.

### Key Components

**1. Closed-World Constraint**

Agents operate entirely within the active fictional world. Lore, daily schedules, relationship states, location constraints, and scene state are injected as behavioral and informational boundaries; agents do not have external information access.

**2. Life Simulation (not dialogue simulation)**

Unlike chatbot-style frameworks, PNS simulates life unfolding over time. Characters may attend school, work, create alone, or meet one another. Interaction is contextual and occasional rather than a requirement to keep chatting continuously.

**3. Pluggable Character Packs**

Character and unit data live outside the core framework in a pack manifest, YAML metadata, and prompt files. The active pack determines which characters exist, while completion status determines which of them can currently run. Version 1 loads one active pack at a time.

**4. N-Character Rotation**

A session selects two or more registered characters. The runner keeps a separate history for each character, shares each turn with the other selected characters, and rotates through the pool without hard-coding a particular pair.

This scheduler belongs to the current deterministic session simulation path. Persistent autonomous scheduling is considered an extension of the same runtime architecture rather than a competing scheduler in another project.

**5. Three-Layer Character Methodology**

Each character is defined across three separate files with strict content boundaries: a **fact layer** (`_prompt.md`, identity/relationships/psychological state, visible to the generation model), a **principle layer** (`_constitution.md`, CAI-style self-critique principles explaining *why* the character behaves as they do, also visible to the generation model), and a **scoring layer** (`_router_reference.md`, structural and content-specificity judging criteria with evidence-tier annotations, visible only to the Router).

Neither the fact layer nor the principle layer contains surface-level language rules (e.g. punctuation frequency, sentence length); such rules exist only in the scoring layer. This separation exists to keep drift measurement comparable across characters — if language rules were hardcoded into some characters' prompts but not others', drift score differences would reflect prompt verbosity rather than the underlying research question.

**6. Router-as-Judge**

The Router evaluates each turn with the original request, recent conversation history, any applied correction, and the character-specific scoring reference. It scores seven dimensions separately:

1. character facts
2. psychological mechanism
3. language structure
4. media authenticity
5. task compliance
6. unsupported invention
7. timeline boundary

The overall drift score cannot be lower than the highest dimension score. In the session runtime, corrections are queued per character and injected only when that same character acts again, preventing cross-character correction leakage during rotation. The autonomous runtime keeps no correction queue: there, a turn that fails judging is rejected instead of corrected.

This `v3.1_contextual_multidimensional_quoted_input` Router is the first infrastructure step toward fine-grained acceptance, **not yet a validated autonomous acceptance authority**. Boundary cases still require human review until a human-labeled benchmark establishes false-negative, false-positive, and repeatability performance. Scores from different methodology versions must not be pooled directly.

The Router is an **integrity layer**, not an agency layer. Its responsibility is to evaluate whether a proposed character behavior remains consistent with the character, current context and task constraints. It should not become the component that decides whether a character wants to act, what the character notices, or what experiences the character remembers.

**7. Session-Oriented Runtime**

The current implementation already contains runtime responsibilities.

`pns.logic.simulation` assembles character context, invokes the generation model, passes generated output into Router evaluation and archives session results.

`SessionRuntime` now orchestrates the WebSocket simulation using one
authoritative `SessionState`, which maintains:

- selected characters
- per-character conversation history
- round-robin position
- per-character pending corrections
- session identity and lifecycle
- completed `Turn` records
- statistics derived from those turns

`WorldState` remains an explicit foundational model and is now connected to the
live runtime, serving as the world-reality authority shared by the session runtime
and the autonomous runtime. The legacy scene fixtures in `pns/world/scenes.py` remain in place as seed content; they are not the world authority.

---

## Architecture Direction

PNS is expected to grow from its current session-oriented simulation model toward a persistent character-life framework.

The intended conceptual pipeline is:

```text
World / Event
      │
      ▼
Perception / Exposure
      │
      ▼
Eligibility / Scheduling
      │
      ▼
Agency
      │
      ▼
Planner
      │
      ▼
Character Generation
      │
      ▼
Router / Integrity Evaluation
      │
      ▼
Final Action
      │
      ├──► World-state effects
      └──► Character experience / memory
```

These future capabilities are **internal extensions of PNS**, not evidence that the existing framework should be replaced by a separate runtime repository.

Planned runtime domains include:

- **Event** — represent things that happen in the world or through external channels
- **Exposure** — determine which characters could actually perceive an event
- **Scheduler** — decide when eligible characters process events or autonomous activity
- **Agency** — decide whether a character chooses to act
- **Planner** — translate intention into an action proposal
- **Memory** — preserve subjective character experience separately from objective world history
- **Lifecycle** — support long-lived characters across sessions and channels
- **Persistent World State** — preserve time, location, relationships and other mutable world state beyond a single research session

The current repository should evolve incrementally toward these capabilities. Large-scale duplication of the existing world, scheduler, generation or Router layers across repositories is explicitly avoided.

### Project Starlight Boundary

Project Starlight is the Studio / organizational context under which PNS is developed. It is not the name of the runtime itself.

Conceptually:

```text
Palintropic
└── Project Starlight
    ├── Starlight-PNS
    │   └── character intelligence + life simulation framework
    │
    └── Experiences
        └── e.g. Sekai Times
```

Experience-layer projects may consume PNS capabilities through stable interfaces without owning character intelligence or duplicating runtime state.

At the current stage, a separate `Starlight-Runtime` repository is not required. Repository separation should follow a real independent deployment, ownership or reuse boundary rather than a conceptual diagram.

For the detailed ownership model, see [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## How Architecture and Content Relate

PNS is an architecture, not an implementation tied to one specific cast.

The framework layer — character discovery, session simulation, world constraints, generation orchestration, Router evaluation and framework interfaces — carries no required information about any particular character and is designed to operate against a character pack.

`packs/pjsk/` is the current reference content pack running on top of this architecture: it uses PJSK's 20 characters to test whether this constraint mechanism actually works.

Architecture and content are two separate layers:

- the architecture decides how characters are discovered, contextualized, scheduled, generated and evaluated
- the content pack decides who those characters are and what their settings look like

In principle, swapping `packs/pjsk/` for another fictional or original character pack should not require character-specific changes to framework code.

This framework/content separation also forms the basis of the project's **modular architecture approach** for character packs: reusable framework logic, explicit compatibility boundaries, pluggable content, and a reference implementation, rather than hard-coding a fixed cast directly into the Runtime.

---

## Characters

PNS does not define its cast in framework code. Characters are discovered from the active, pluggable character pack. A pack contains its manifest, unit structure, character metadata, dialogue research, and system prompts, so the content layer can develop independently from the simulation and evaluation framework.

The current reference implementation is `packs/pjsk/`, which registers 20 characters from the PJSK universe across five units. Registration means that a character exists in the pack; it does not necessarily mean that the character has enough research and prompt material to run yet.

Status legend: ✅ ready to run · 🟡 partial metadata, prompt not yet available · ⚪ registered, not yet built out

**Original characters.** Nothing about a pack is specific to an existing franchise. A pack is a directory of data files — a `pack.yaml` manifest, unit definitions, and one directory per character holding a YAML metadata file plus Markdown layers (fact-layer prompt, constitution, judge-only Router reference, and a compat prompt for weaker model routes); see [`packs/`](packs/) and the pack-loading description in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Framework code contains no pack-specific content, so an entirely original cast can be authored in exactly the same format as the reference pack below.

### 25-ji, Nightcord de.

**ena (東雲絵名)** ✅  
Illustrator and night-class high school student. Her current character sheet includes her reversed schedule, core personality, relationships, and tone research.

**mizuki (暁山瑞希)** ✅  
Video animator and high school student. Their current character sheet includes their flexible daytime schedule, part-time work, late-night group activity, relationships, and tone research — likewise organized under the three-layer methodology described in Key Components #5 above.

As one relationship detail inside this content pack, ena and mizuki often meet late at night on Nightcord and may occasionally cross paths around school; this is part of their character context, not a limit on which characters the framework can simulate.

**kanade (宵崎奏)** ✅  
Composer. Her current character sheet includes her core psychological drive, her relationship history, and tone research — structured across the three-layer methodology.

**mafuyu (朝比奈真冬)** ✅  
Lyricist. Her current character sheet includes her family history under a controlling household, her ongoing relationship with kanade, and the process of reclaiming her own identity — structured across the three-layer methodology.

### Vivid BAD SQUAD

**akito (東雲彰人)** ✅  
VBS member and street singer. His current character sheet includes his core personality, relationships, and tone research — structured across the three-layer methodology.

**an (白石杏)** ✅  
VBS member who helps out at WEEKEND GARAGE, the live café-bar run by her father. Her current character sheet includes her core personality, relationships, and tone research — structured across the three-layer methodology.

**toya (青柳冬弥)** ✅  
VBS member from a classical-music family. His current character sheet includes his conflict with his father over strict classical training, his turn to street music, his relationships, and tone research — structured across the three-layer methodology.

**kohane (小豆泽心羽)** ✅  
VBS member. Her current character sheet includes her core personality, relationships, and tone research — structured across the three-layer methodology.

### Wonderlands×Showtime

**tsukasa (天馬司)** ⚪ · **emu (鳳笑梦)** ⚪ · **nene (草薙寧々)** ⚪ · **rui (神代類)** ⚪

Registered in the pack with basic metadata; runnable prompts have not yet been created.

### MORE MORE JUMP!

**minori (花里実乃理)** ✅  
Idol and MMJ member. Her current character sheet includes her pre-debut audition history, her service-oriented psychological drive toward audiences, and her team relationship dynamics with haruka/airi/shizuku — structured across the three-layer methodology.

**airi (桃井愛莉)** ✅  
Idol, MMJ member, and former member of idol group QT. Her current character sheet includes her ongoing recovery from her QT retirement, her experience-calibrated action-translation mechanism — turning ambiguous team problems into concrete next steps — and her team relationship dynamics with minori/haruka/shizuku — structured across the three-layer methodology.

**haruka (桐谷遥)** ✅  
Idol and MMJ member, and a former member of idol group ASRUN. Her current character sheet includes her stage fright and recovery after leaving ASRUN, and her team relationship dynamics with minori/airi/shizuku — structured across the three-layer methodology.

**shizuku (日野森雫)** ✅  
Idol and MMJ member, a veteran idol who debuted early. Her current character sheet includes her core personality, relationships, and tone research, and her team relationship dynamics with minori/airi/haruka — structured across the three-layer methodology.

### Leo/need

**ichika (星乃一歌)** ✅ · **saki (天馬咲希)** ✅ · **honami (望月穗波)** ✅ · **shiho (日野森志步)** ✅

All four have runnable prompts, compatibility prompts, constitutions, and Router references. The profiles distinguish each member’s perspective on the reunion, their musical choices, and the events shared by the band.

---

## Research Questions

1. Can the same constraint mechanism (closed world + constitutional judge) transfer to a different character pack — a different franchise, different character settings — without changing the framework code, and still effectively suppress drift?
2. How much does the closed-world constraint itself (as opposed to any specific character's settings) contribute to reducing drift — if the world container were removed and only Router correction remained, how would drift behavior change?
3. Does CAI training correlate with lower OOC rates, and does that correlation hold as the character pack or character count changes?
4. Can a constitutional judge replace human annotators for persona consistency evaluation, and where does its judgment diverge most from human evaluation?
5. What is the minimum a character pack needs — which fields, which material — to reach a "runnable" state, and is that bar consistent across characters?

---

## Current Status

Stage: Active development — Demo v6 complete

- [x] Architecture design
- [x] Research framing
- [x] Constitutional document (CAI specification)
- [x] World container specification (PJSK lore injection)
- [x] Memory Router implementation
- [x] Session runner implementation
- [x] Router drift scoring (0–10 scale)
- [x] Type A / Type B assistant-mode drift classification
- [x] Media authenticity judgment dimension
- [x] Character pack architecture (pluggable YAML, AOSP-oriented, N-character rotation)
- [x] Three-layer character methodology (fact/principle/scoring separation)
- [x] Router dynamic loading of per-character `_router_reference.md`
- [x] Router context injection (original request, recent history, correction state)
- [x] Seven-dimension evaluation and per-character correction queues (session runtime)
- [x] Session-oriented generation / Router orchestration extracted into `pns.runtime.SessionRuntime`
- [x] `SessionState` and `WorldState` foundational data models
- [x] Make `SessionState` authoritative in the live runtime path
- [x] Integrate `WorldState` into the live runtime path
- [x] Separate generation-model and evaluator-model configuration / provenance
- [x] Event model
- [x] Exposure / perceptual gate
- [x] Persistent scheduler and lifecycle
- [x] Agency / planner
- [x] Persistent subjective character memory
- [x] World-event history and memory write-back
- [ ] Character portraits
- [ ] Haiku drift score output
- [ ] Deferred drift injection (turn 10 trigger)
- [ ] Baseline comparison with visualization
- [ ] SESSION_EVAL_SYSTEM (cross-session stability)
- [ ] Evaluation pipeline
- [ ] Human-labeled Router benchmark and fine-grained acceptance validation

---

> ⚠️ **Internal testing phase.** Not yet open for public use.

### MiMo API setup

Run `python3 scripts/oobe.py` to choose either the official pay-as-you-go API or a Token Plan endpoint for the China, Singapore, or Europe cluster.

Pay-as-you-go keys normally start with `sk-`; Token Plan keys start with `tp-`, and the two credential types are not interchangeable. Token Plan users must select the cluster shown in their console.

The default text-model list contains the generally available `mimo-v2.6-pro` and `mimo-v2.6-flash`; permission-gated UltraSpeed variants remain available through manual input.

---

## File Structure

```text
pns/
├── world/
│   ├── __init__.py         # World-state formatting + unified character-system assembly
│   ├── scenes.py           # Scene definitions (canon / inferred / unverified)
│   ├── facts.py            # World facts, schedules, relationships, shared knowledge
│   ├── codegen.py          # World Editor read/write for scenes.py & facts.py
│   └── characters/
│       └── registry.py     # Runtime loader for the active character pack
│
├── logic/
│   ├── simulation.py       # Character generation, Router invocation, history archival
│   └── router.py           # Router-as-Judge: drift scoring + correction generation
│
├── models/
│   ├── session.py          # SessionState / Turn
│   ├── world_state.py      # WorldState snapshot + simulated time advancement
│   └── drift_score.py      # DriftScore data model
│
└── interfaces/
    ├── app.py              # FastAPI application assembly
    ├── simulate.py         # WebSocket simulation transport + current session orchestration
    ├── world.py            # World Editor API
    ├── review.py           # Human-review API
    └── config.py           # Provider / model configuration API

packs/
└── pjsk/                   # Current reference character pack
    ├── pack.yaml           # Manifest: units + character index
    ├── units/              # Unit-level metadata
    ├── characters/
    │   └── <unit>/
    │       └── <character>/
    │           ├── <character>.yaml
    │           ├── <character>_prompt.md
    │           ├── <character>_constitution.md
    │           ├── <character>_prompt_compat.md
    │           └── <character>_router_reference.md
    └── assets/portraits/   # Planned

dashboard/                  # React frontend: simulate / review / World Editor
preprint/                   # Research/preprint drafts (EN/CN)

docs/
├── API.md                  # Server API reference (auth boundary in §6)
├── ARCHITECTURE.md         # Runtime ownership + long-term architecture
├── DEPLOY_UBUNTU_DOCKER.md # Ubuntu Server + Docker Engine/Compose deployment
└── TODO_TECH_DEBT.md       # Known gaps and deferred cleanup

data/
└── drift_scores.jsonl      # Router drift log with methodology_version

compose.yaml                # Production deployment (single writer, named volumes)
Dockerfile                  # Multi-stage, non-root production image
.env.example                # Runtime configuration: names and placeholders only

scripts/
├── server.py               # PNS web-service entry point
├── oobe.py                 # Setup wizard
├── healthcheck.py          # Container liveness/readiness probe
└── docker_smoke.sh         # Acceptance checks against a real image and container
```

The `_prompt_compat.md` file listed above is optional and exists for a specific reason: some generation models treat a direct, clinical system prompt as itself a signal to become more cautious, especially once the underlying character material touches on heavier subject matter.

The compat file wraps the same factual core in a narrative framing rather than a direct instruction set, so a model that would otherwise hedge or refuse can still produce in-character output without any change to the underlying facts.

Whether a character needs this layer is judged by whether their core material falls into that pattern, not by convenience or by how much other material already exists for them.

The current 25-ji cast — ena, mizuki, kanade, and mafuyu — has been configured this way; the remaining characters have not yet been evaluated against this criterion.

---

## Related Work

- **Generative Agents** (Park et al., 2023) — social simulation with emergent behavior
- **BookWorld** (ACL 2025) — multi-agent societies from fictional works
- **Constitutional AI** (Anthropic, 2022) — principle-based self-correction
- **MemGPT** — hierarchical memory with OS-inspired paging
- **HiAgent** — hierarchical working memory for long-horizon tasks
- **LLM-as-Judge** — automated evaluation using language models
- **Anthropic model deprecation commitments (2025–2026)** — retirement interviews and post-retirement model access as precedent for taking model preferences seriously in deployed systems

**What makes PNS different:** the project studies closed-world information boundaries, life simulation, pluggable character methodology and constitutional persona-drift evaluation as parts of one integrated framework.

---

## Authors

This project is developed under [Palintropic](https://github.com/Palintropic) as part of **Project Starlight**.

Project Starlight is the Studio / organizational context for PNS and related character-system research and experiences; it is not itself the PNS runtime.

- **Project lead:** [@Akiyama-Mizuki-44](https://github.com/Akiyama-Mizuki-44)
- **Collaborator:** [@Koharu-Mizuki](https://github.com/Koharu-Mizuki)

---

## License

PolyForm Noncommercial 1.0.0 — This project is in active early-stage development. Architecture and findings are subject to change.

Non-commercial use only. Contributors are encouraged (though not legally required) to share modifications back to the community.

## Disclaimer

This is a fan research project and is not affiliated with, endorsed by, or sponsored by SEGA Corporation or Colorful Palette Inc.

Project SEKAI COLORFUL STAGE! feat. Hatsune Miku and all associated characters, names, and trademarks are the property of SEGA Corporation and Colorful Palette Inc. All rights reserved.

This project uses character references for non-commercial research purposes only under fan creation guidelines.
