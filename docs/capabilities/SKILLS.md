# Skills

A skill is a company's own procedure as data that ARC can run: what it needs, what it checks, what it decides, who must
approve and what it does. Nothing in a skill is code, and nothing in it is ever evaluated as code. The format is
[`src/arc/domain/skill_definition.py`](../../src/arc/domain/skill_definition.py).

## What a skill consists of

| Part | Meaning |
|---|---|
| `inputs` | Named values with a type: text, number, yes or no, date, or one of several choices |
| `steps` | Run in order. There are no jumps or loops, so every run ends |
| `outputs` | What the run returns |
| `verify` | Conditions checked after the last step. If one does not hold, the run failed |
| `allowed_roles` | Who may run it, on top of the normal permissions |

| Step | What it does |
|---|---|
| `check` | A rule that must hold. If it does not, the run ends as `refused` with the rule's own explanation |
| `decide` | Picks a value: the first case that fits, else the default. Exceptions come first |
| `approval` | Stops until a person approves the message |
| `tool` | Calls one platform tool |

Every step can have a `when` condition, which is how an exception skips a rule, and `sources`: the exact words of the
document it comes from.

## From draft to use

```text
written by a person, or extracted from documents ─► draft ─► a person reviews each rule next to its source ─► published
```

- Only a published version runs. Publishing names the version that was read, so a draft that changed meanwhile is refused.
- One draft exists at a time and the published version keeps running until a new one is published. Old versions are kept.
- A draft lists `problems`, which block publishing (an unknown tool, a missing input), and `hints`, which do not: a number
  that its quote does not contain is the most likely misreading.
- When words that a skill quotes disappear from their document, the skill is marked for review. It keeps running until
  somebody decides.
- A skill that was ever published can be archived, not deleted, so its past runs stay readable.

## A run

| Status | Meaning |
|---|---|
| `succeeded` | Every step ran and the final conditions held |
| `refused` | A rule or a person said no. This is a normal answer, with its reason |
| `approval_required` | Waiting for a decision |
| `denied` | The person, or this tool's policy, does not allow it |
| `failed` | Something did not work, with an `error_kind` |

All of them are `200` responses. `400` means the inputs do not fit, `409` that the skill cannot run at all.

- A waiting run is continued by the person who started it, and by nobody else. The server continues from its own encrypted
  record, with the version it started with; the caller sends only the run's id. Without `CONNECTOR_ENCRYPTION_KEY` a skill
  that needs an approval ends as `failed` (`resume_unavailable`) before anybody is asked.
- An approval is bound to the exact values, needs a second person and works once. An approval step directly before a tool
  that needs approval asks one question, not two. See [approvals](APPROVALS.md).
- Each run stores the inputs it used and what happened at each step. Personal data is masked in it; the person who starts or
  continues a run sees the real values in the response.

## What a skill cannot do

- **Give itself rights.** Every action goes through `ToolExecutionService`, which checks permission, policy, approval and
  input again. `skill:execute` is not a master key: the caller needs each permission the tools declare.
- **Cross companies.** The company comes from the sign-in, never from a skill, an input or a model.
- **Run unreviewed.** Extraction and the agent can neither publish nor approve.

| Action | Permission |
|---|---|
| Read skills and every run of the company | `skill:read` |
| Read one's own runs | none beyond membership |
| Run | `skill:execute`, and what each tool declares |
| Write, publish, reject, pause, archive | `skill:create`, `skill:update` |
| Delete one that was never published | `skill:delete` |

## Known limits

- Three tools exist: `post_channel_message` posts to Slack, `grant_temporary_access` and `check_service_health` are
  simulated. More follow with the connectors. A development start adds a simulated `open_task`, for the five demo skills in
  [`src/arc/setup/demo_skills.py`](../../src/arc/setup/demo_skills.py).
- A run that a webhook started and that waits for an approval cannot be continued yet, because nobody started it.
- "Or" is written as several cases or steps. There is no loop over a list.
