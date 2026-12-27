# `cogno_meter.reports`

What was spent, told to whoever may know it. This package reads a ledger and an audit trail, through small
protocols, and answers in text and in figures. It writes no query and holds no connection.

| Module | What it owns |
| --- | --- |
| `costs` | `CostReports`: a window cut by day, conversation, person, room, model or persona; the summary, the breakdown by stage, one person's profile. |
| `ask` | `answer_cost_question`: the arguments of a language model's cost tool, turned into one report. |
| `words` | Which cut and which window a message names, in Portuguese, Spanish and English. |
| `windows` | The stretch a figure was added up over, and the name its header gives it. |
| `access` | Whose figures a role may see. |
| `names` | How a typed name finds one person or one room. |
| `trail`, `redact` | `TrailReports`, the audit trail of a company, and the masking of secrets. |

Yours: the stores, the directories, the role names, the search for a near name, the words of
`ReportLabels`, and the description a model reads of the tool.

## The cost of a company

```python
import asyncio
import time

from cogno_meter.ledger import InMemoryUsageEventStore, LedgerRules, UsageEvent
from cogno_meter.reports import CostReports, reach_of_roles

rules = LedgerRules(unstamped_rate=5.0)
ledger = InMemoryUsageEventStore(rules)
reports = CostReports(ledger, rules=rules, tz_name="America/Sao_Paulo",
                      reach_of=reach_of_roles(everyone={"owner"}, own={"clerk"}))


async def main():
    now = time.time()
    await ledger.record_many([UsageEvent(
        tenant_id="bakery-one", period=time.strftime("%Y-%m", time.gmtime(now)), stage="ego",
        model="m-small", modality="llm", tokens_in=900, tokens_out=100, total_tokens=1000,
        provider_cost_usd=0.02, identity_id="rosa", created_at=now - 1, persona_id="coach")])
    answer = await reports.figures(tenant_id="bakery-one", role="owner", granularity="persona")
    print(answer.text)            # - coach: 1,000 tokens | R$ 0.1000
    print(answer.data["total"])   # the same figures, not rounded, for a chart


asyncio.run(main())
```

An answer carries its **status**:

| Status | Meaning |
| --- | --- |
| `MEASURED` | The figures were read. Nothing spent is then a measured zero. |
| `REFUSED` | Who asked may not see it, or it asks for something that is not there. |
| `UNREAD` | A read failed. `data` is `None`, never zeros. |

1. **One company per report.** `tenant_id` is required, and a blank one is refused. A room, a person or a
   profile that comes back from a store as another company's is dropped or fails the read.
2. **`reach_of` opens, and nothing else does.** `Reach.EVERYONE` shows the company and each person in it;
   `Reach.OWN` shows only the rows of `caller_id`, and refuses a question that names anybody else. It does not
   tell which rooms the company has either: a `group` is looked for among the rooms they used in that window,
   and a wrong name, a near one, a name that two rooms have and a room they did not use end in one sentence,
   after the same reads. No check, a check that raises and any other answer refuse.
3. **`caller_id` comes from your session.** `user_id` and `person` are arguments a model writes. `None`, the
   default of both, is the company as a whole; a blank one is `REFUSED`. A tool whose schema fills an argument
   the model left out with `""` turns it into `None` before it asks.
4. **Every figure names its window.** The reports about one person that are not a cut add up their whole
   history, and say so beside the window that was asked for. A window ends today, in the zone of the
   company: a month asked for while it is running has no line for the days to come, and one that has not
   begun is `REFUSED`.
5. **A report about a person is about that person.** The summary and the breakdown by stage of somebody who
   sees everybody are the company's: with a person named they are `REFUSED`, and never the company's total.
   `dimension="user"`, or a `granularity`, answers for one person. The same goes for a room and for a window:
   without a `granularity` a `group` is `REFUSED`, and the company's reports answer for a `period` or for dates
   that run up to today and refuse the ones that end before. One's own summary and breakdown by stage add up a
   whole history, and refuse them all. A `group` of spaces is a group nobody has, and never the company. No
   report takes a persona or a channel to narrow by.
6. **The lines add up.** A report of many lines is cut at 31, and says how many more there are and what
   they cost (`more`). The parts of a line are cut and said the same way (`series_more`). When the lines
   cannot make the total (a turn was written in the middle of the read, or the store lost a line) the cut is
   read once more, and one that is still open is `UNREAD`: never a negative remainder, and never a zero.

`CostReports` names every way to be less strict:

| Option | Default | What `True` gives up |
| --- | --- | --- |
| `raw_ids` | `False` | The ids of people, conversations and rooms are printed. Over a messaging channel they are phone numbers and chat addresses. |
| `unread_directory_is_empty` | `False` | A directory that is down reads as one with nobody in it. |
| `list_rooms_when_unknown` | `False` | A room name nobody has is answered with the names that are registered, to who sees everybody. |

Without `search_name` only an equal name finds a person, and without `search_room_name` only an equal name
finds a room. Each is called as `search(query, [(id, label), ...], said=..., near=...)`, and answers an object
with an `outcome`:

| `outcome` | What it says | What comes with it |
| --- | --- | --- |
| `"sure"` | This is the one. | `chosen.id` |
| `"ask"` | One of these, or something near them: ask. | `options`, each with its `id` |
| `"left_out"` | Every room that fits is one the person asked to leave out ("everything but the ovens"). It comes before `"ask"`: two rooms of one name are left out together. | `chosen.id`, of any of them |
| `"none"` | Nobody has that name. It never stands for a room that was left out, whoever asks. | |

An answer that names nobody on the list is a failed search, not a "nobody by that name". So is a
`"left_out"` in the search of a person. For who sees only their own figures a search for a room that failed
ends in that same one sentence, and the log says that it failed (`report_name_search_failed`).

- **`near` says how near a name may be, and it depends on who asks.** It is `True` for who sees everybody. It
  is `False` for who sees only their own figures: then only a whole registered name, or an id, may be
  `"sure"`. A first name that finds somebody says that nobody else has it.
- **`said` is what the person wrote**, for the search of a room; it is blank for a person. Only your search
  reads it: **without `search_room_name`, or with one that does not look at `said`, a room is read even when the
  sentence leaves it out.** A room that the sentence leaves out is `"left_out"` whatever `near` is, and with
  that answer it is not read. Its id does not get around that: a room found by its id is asked about once, by
  its registered name and with no other room of that name on the list. `"left_out"` is the answer that counts
  there, and an answer that does not have that room (`"none"`, or another one) is a search that failed. An
  `"ask"` that offers that room says that it was not left out, and it is read: never offer one that was.
- An `"ask"` about people names them, up to three. When there are more, when one name is all there is and
  several people have it, or when several are offered and the name that was typed is one of them, the answer
  asks for a narrower name or the id. One person alone is always offered by name, so answer `"sure"`, and not
  `"ask"`, when it is their whole name that was typed.
- **The rooms somebody used are read with the `group` cut**, so the question about a room of who sees only
  their own figures needs `LedgerRules.rooms`, whatever cut it asks for. Without it the answer is `UNREAD`.

## A question a model asked

```python
answer = await answer_cost_question(
    reports, CostQuestion(granularity="day", person="Rosa"),
    tenant_id=session.tenant_id, role=session.role, caller_id=session.user_id,
    in_shared_room=session.is_group, said=message_text)
```

The person's words win over the model's argument when they name exactly one cut or one window, and
`evidence` says which decided. `in_shared_room` is required: unless it is the literal `False`, a question
about what one person spent is answered with `PER_PERSON_COST_PRIVATE`. `is_person_cost_cut` is that rule
alone, for whoever stops the call before it is made.

A question is about one person when it has a `user_id` or a `person`, asks for a profile, or cuts by `user`,
`group_member`, `message` or `session`: a conversation counts as one person's, and its id is often made of
their address. In a room it is refused to everybody, with `own_totals_in_rooms=True` too. What a room may ask
for is the company by `day`, `week`, `month`, `persona`, `model` or `group`, and by stage.

| `AskPolicy` | Default | What the other value gives up |
| --- | --- | --- |
| `own_totals_in_rooms` | `False` | `True`: in a room, somebody who sees only their own figures reads them aloud. |
| `raw_evidence` | `False` | `True`: the evidence repeats the arguments as a model wrote them, names included. |
| `elsewhere` | `""` | A sentence for a dimension the ledger does not have: where your business keeps it. |

## The audit trail

```python
trail = TrailReports(audit_store, may_read=lambda role: role == "owner",
                     view=ClosedView(detail_keys=("outcome", "count")))
answer = await trail.read(tenant_id="bakery-one", role="owner", query="LOGIN", period_hours=48)
```

`ClosedView` shows the action, the kind of each party (`contact`, `staff`, `panel_login`, `system`) and
the listed fields of the detail; a query finds a row by its action alone. `OpenView` prints the ids, finds a
row by a whole id too, and shows what its `detail_of` returns with the secrets masked: it is for a reader who
may see every person of the company. A read walks at most ten pages, and when there were more it says how
many rows it read. A store may cut a page short: only an empty page is the end of the trail.

`redact_secrets` masks what a key introduces (`password=…`, `API Key: …`, `"token": "…"`), in JSON and in JSON
written inside JSON, the password of an address (`postgresql://user:…@host`), a bearer token and a PEM block.
A value goes to the end of its line, unless a quote opens it and the same quote closes it: a number under a
quoted key takes what comes after it too. A key inside a value has a value of its own. The cost is in
proportion to the length of the text. It is a net, and not a promise: a secret that nothing introduces is not
recognised, so `detail_of` is still where it has to be left out.
