# Which report changed the forecast?

Alder Kiln Systems builds industrial kilns. Its October update says it **reaffirms** revenue guidance of USD 108–118 million. Was that always the plan?

Start with [the October report](raw/unfiled/q3.txt). Then compare what the wiki said after each update. Every link below opens a saved file. You can follow the example without running a server.

| Report | Revenue outlook | Saved page | What changed |
| --- | --- | --- | --- |
| [23 April](raw/unfiled/q1.txt#L5-L10) | USD 120–130m | [Q1 · 67249cbb](revisions/q1.md) | December sign-off assumed |
| [6 August](raw/unfiled/q2.txt#L5-L11) | USD 108–118m | [Q2 · e4a63563](revisions/q2.md) | [First cut](revisions/q1-q2.diff) |
| [29 October](raw/unfiled/q3.txt#L5-L10) | USD 108–118m | [Q3 · 2270c902](revisions/q3.md) | [Site ready, sign-off pending](revisions/q2-q3.diff) |

## Did the company lose an order?

**Both orders remained in the backlog.** [April’s report](raw/unfiled/q1.txt#L9-L10) explains why the date matters. The company recognizes revenue when the customer signs off. In [August](raw/unfiled/q2.txt#L9-L11), it reported a move to January 2027, shifting USD 12 million of expected revenue out of 2026.

The midpoint fell from USD 125 million to USD 113 million. The operating margin forecast stayed at 14–16% in all three reports. [October](raw/unfiled/q3.txt#L9-L10) confirmed site preparation was complete. It did **not** confirm final acceptance.

## Check what was knowable in April

Open the [April page](revisions/q1.md) and follow its Q1 citation. You can see the December assumption. The later delay first appears in the [August diff](revisions/q1-q2.diff). The documents establish when management reported the delay. They don’t tell us when management first learned of it.

## Repeat with your own model

On a [configured server](../../docs/self-hosting.md), create an empty wiki. Download and upload the three original text files in report order. Wait for **Saved automatically** after each upload. Record each revision with `wiki log WIKI` and check the page path after each import. [Read an earlier revision](../../docs/clients.md#history-and-rollback) or [check a citation](../../docs/walkthrough.md#check-a-citation). Your model can produce different text, paths and links. Imports can incur model charges.

## About this example

The reports are fictional. A scripted worker wrote the sample summaries. Wiki Hub 7.1.6 ingested the reports, saved three versions of `wiki/outlook.md` and returned them through MCP. These snapshots preserve the saved text. The [capture record](revisions/record.json) lists local test revision IDs, original paths, extraction paths and file hashes. Those revisions belong to the disposable example wiki and cannot be used on another server or as GitHub commit links.
