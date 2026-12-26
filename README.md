# Wiki Hub

**Turn your documents into a Markdown wiki. See what changed and open the source that changed it.**

Wiki Hub is a self-hosted LLM wiki. Add a PDF, spreadsheet or note and your model updates
the relevant pages. Wiki Hub keeps the original file and records each accepted update in
Git. You and your AI assistant can revisit the same page at the same revision.

[Explore three reports without installing anything](examples/research/README.md) · [Self-host](docs/self-hosting.md) · [Connect an assistant](docs/clients.md#connect-claude-or-chatgpt)

## When did the company cut its forecast?

The [October report](examples/research/raw/unfiled/q3.txt#L5-L6) reaffirms Alder Kiln’s
revenue forecast. Read it on its own and you’ll miss the **$12 million cut**.

Here’s what changed on the same wiki page between
[April](examples/research/revisions/q1.md) and [August](examples/research/revisions/q2.md).

```diff
-Revenue guidance • USD 120–130 million
+Revenue guidance • USD 108–118 million

 Operating margin guidance • 14–16%
```

On **6 August**, Alder Kiln reported that the customer had moved sign-off on two kiln
lines to January 2027. Both orders remained in the backlog.
[Read the August report](examples/research/raw/unfiled/q2.txt#L5-L11) or
[see what October added](examples/research/revisions/q2-q3.diff).

*Fictional company, scripted summaries. Wiki Hub saved each revision in a local test. The
example includes the original reports and both Git diffs.*

## What you can do with your wiki

- **Follow a claim back to its source.** Search the wiki and extracted text together. Each
  result has a path and revision. Open that version or retrieve the original file.
- **Keep using your editor.** Clone the wiki, edit Markdown and review changes with Git.
  Fetch large originals with Git LFS. [Sync a local copy](docs/clients.md#device-sync-git)
- **Decide who gets access.** Keep private research and a shared handbook on one server.
  Give a registered agent read or contribution access to selected wikis.
  [Manage permissions](docs/access.md)

## Try it with your documents

**Already have a server?** Sign in, create a wiki and upload one document. Wait for
**Saved automatically**. Refresh the overview and open
**Browse files → Extracted references** to compare the text with your original. The
[step-by-step walkthrough](docs/walkthrough.md) shows the real interface and two small
uploads.

**Setting up a server?** The [installation guide](docs/self-hosting.md) uses a
[release archive](https://github.com/benjamin-di/wiki-hub-server/releases/latest) and a
matching prebuilt image for Linux amd64 or arm64. You’ll need Docker Compose, Python, a
reverse proxy, three HTTPS hostnames and a compatible model endpoint. The example includes
Forgejo and Pocket ID.

**Using an assistant?** Connect
[Claude or ChatGPT](docs/clients.md#connect-claude-or-chatgpt) via the Model Context
Protocol (MCP), or run [a local client](docs/clients.md#cli-and-local-mcp). After adding
the three reports, ask this question.

> When did Alder Kiln first lower its 2026 revenue forecast? What stayed the same? Cite the original reports with their file paths and Git revisions.

## What leaves my server?

Your private Git repositories hold the documents and wiki pages. The
[model worker](docs/ingest-runner.md) sends source material and wiki context to your
configured endpoint. A hosted provider can receive this content and charge for it. A
citation error can trigger one additional correction request.

Wiki Hub checks that citations resolve. You decide whether the source supports the claim.
Read the [security policy](SECURITY.md) and
[backup instructions](docs/operations.md#backup-and-restore) before storing sensitive
material.

## Documentation

- [Browser and sharing](docs/web-ui.md) · [Desktop sync](docs/dav-spike.md) ·
  [Network drive](docs/drive.md) · [Search](docs/search.md)
- [CLI reference](docs/cli-reference.md) · [Agent setup](docs/access.md#registered-agents)
  · [History and rollback](docs/clients.md#history-and-rollback)
- [Operations](docs/operations.md) · [Document extraction](docs/extraction-service.md) ·
  [Optional document reader](docs/reader.md)
- [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
