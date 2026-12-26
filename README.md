# Wiki Hub

**A self-hosted knowledge base that AI maintains and you can verify.**

Give Wiki Hub a PDF, spreadsheet or note. It uses your chosen model to update
a Markdown wiki, keeps the original file and records the change in Git.
Read the pages in your browser or ask an assistant to trace an answer back
to the documents behind it.

[Try the walkthrough](docs/walkthrough.md) · [Self-host with Docker Compose](docs/self-hosting.md) · [Connect an assistant](docs/clients.md) · [Latest release](https://github.com/benjamin-di/wiki-hub-server/releases/latest)

![Wiki Hub showing a workshop page with opening hours before and after a schedule change, links to both sources and the page revision](docs/images/hours.png)

*The real web interface with fictional workshop notes and a fixed example of model output.*

## Does the workshop still open at 09:30?

The [original notes](examples/starter.txt) say yes. A [later announcement](examples/schedule-update.txt)
moves opening time to 10:00, effective November 1. If you’re visiting on
October 29, the original time still applies. On November 3, arrive at 10:00.
Closing time stays at 17:00.

[Follow the example](docs/walkthrough.md) to inspect both records, save the
first revision and reopen it after the update. You can compare the two source
files here on GitHub before installing anything.

## Why use Wiki Hub?

- **Keep the evidence.** Compare a maintained page with the extracted text or
  fetch the original file. Search results include a path and Git revision
  so you can read exactly what your assistant saw.
- **Keep working in Markdown.** Clone a wiki, inspect its history and edit
  pages with your preferred tools. Git LFS lets you fetch large originals
  when you need them. [Sync a local copy](docs/clients.md#device-sync-git)
- **Share selectively.** Keep a private research wiki and a shared team
  handbook on the same server. Give a registered agent permission to read
  one wiki or contribute sources to it. [Manage access](docs/access.md)
- **Find earlier decisions.** Search pages and extracted text by phrase,
  exclude terms or enable optional multilingual search by meaning.
  [How search works](docs/search.md)

## Get started

**Already have a server?** Sign in, choose **Create wiki** and upload the
[sample notes](examples/starter.txt). Wait for **Saved automatically** under
**Recent source activity**, then refresh the overview and open **Browse files →
Extracted references** to check the text.

**Hosting your own?** The [installation guide](docs/self-hosting.md) uses a
release archive and a prebuilt Linux image for amd64 or arm64. You’ll need
Docker Compose, three HTTPS hostnames, a reverse proxy and a compatible model
endpoint. The example includes Forgejo for private repositories and Pocket ID
for sign-in.

## Ask your assistant

Connect [Claude or ChatGPT](docs/clients.md#connect-claude-or-chatgpt)
to your server’s `/mcp` endpoint, or run [a local MCP client](docs/clients.md#cli-and-local-mcp)
with `wiki mcp`. After adding both sample files, try this question.

> What time does the workshop open on October 29 and November 3, 2026?
> Read both sources and cite each file path and Git revision.

The Model Context Protocol (MCP) tools let an assistant search and read
the wikis it can access. You can [check the same citations from the terminal](docs/walkthrough.md#check-a-citation).

## Where does my data go?

Each wiki lives in a private Git repository on your server. The
[model worker](docs/ingest-runner.md) sends source material and wiki context
to the endpoint you configure. A hosted provider can receive that content
and charge for processing it. Invalid citations can trigger one additional
correction request. Provider failures stay visible for review.

Wiki Hub checks that citations resolve. You decide whether the source
supports the claim. Review the [security model](SECURITY.md) and
[backup procedure](docs/operations.md#backup-and-restore) before storing sensitive material.

## Documentation

- [Browser and sharing](docs/web-ui.md) · [Desktop sync](docs/dav-spike.md) · [Network drive](docs/drive.md)
- [CLI reference](docs/cli-reference.md) · [Agent setup](docs/access.md#registered-agents) · [Access and recovery](docs/access.md)
- [Operations](docs/operations.md) · [Document extraction](docs/extraction-service.md) · [Optional document reader](docs/reader.md)
- [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
