# When did the workshop change its hours?

Start with two fictional documents. The [workshop notes](../examples/starter.txt)
give the original hours. The [update](../examples/schedule-update.txt) changes
one fact on a future date. Read them here or try the steps on a
[configured server](self-hosting.md). Each import can incur model charges.

## Add the original notes

1. Sign in and choose **Create wiki**. Enter **Community workshop** as the
   title and create it. Use a new, empty wiki for this example.
2. Download `starter.txt` from the link above. Choose **Upload a file**,
   select it and click **Add source**.
3. Wait for **Saved automatically** in **Recent source activity**. If the
   upload response is lost, choose **Check submission** before trying again.
   If the job fails, inspect its status before resubmitting.
4. Refresh the overview. Under **Browse files → Extracted references**, open
   the entry for `starter.txt`. Verify that it says **09:30** to **17:00**.

To revisit this exact version later, [sign in to the CLI](clients.md#cli-and-local-mcp)
now. Replace `WIKI_ID` with the permanent ID under the wiki title.

```sh
wiki search WIKI_ID "workshop opens"
```

Save the `path` of the hit for the original notes under `reference/` and the
full `revision` from the result. The browser shows a shortened revision.

## Add the correction

Return to the overview. Upload `schedule-update.txt` as a second source.
Wait for **Saved automatically** on the new job and refresh. Expand
**Extracted references** again. You should now see both documents.

![Browse files showing the two extracted references for starter.txt and schedule-update.txt](images/references.png)

Open the update and compare its recording date, October 27, with its effective
date, November 1. Then inspect the maintained page under **Pages**.

![A workshop page linking the October 29 and November 3 opening times to their sources](images/hours.png)

These screenshots show Wiki Hub running with a test account and a fixed
worker response. Your model may choose different wording, file names and
links. The two extracted references let you check its work independently.

## Check a citation

Ask a [connected assistant](clients.md#consulting-and-filing-through-mcp)
when the workshop opens on Thursday, October 29 and Tuesday, November 3,
2026. Ask for the source paths and revisions. Compare the answer to these
expected values.

| Visit | Opens | Closes | Evidence |
| --- | --- | --- | --- |
| October 29 | 09:30 | 17:00 | Original hours, before the change takes effect |
| November 3 | 10:00 | 17:00 | Updated opening time and the unchanged closing time |

Repeat the search. Use a returned file path and full revision in the read
command, then try the pair you saved before the update. Quote paths that
contain spaces.

```sh
wiki search WIKI_ID "workshop opens"
wiki read WIKI_ID "FILE_PATH" --revision FULL_REVISION
```

To retrieve an original, use its exact `raw/` path from the source header
and the corresponding revision. Pick a new output filename. Existing files
are never overwritten.

```sh
wiki docs get WIKI_ID "RAW_PATH" --revision FULL_REVISION --output ./workshop-copy.txt
```

## Import from the terminal instead

For a fresh run, create an empty wiki using an available ID. From the release
directory, run the following commands after [CLI sign-in](clients.md#cli-and-local-mcp).

```sh
wiki create workshop --title "Community workshop"
wiki contribute workshop examples/starter.txt
```

Use the returned job `id` for `JOB_ID`. The submission ID is for recovering a
lost reply. It is separate from the job ID.

```sh
wiki status JOB_ID --wait
```

Continue only after success. Without `--wait`, a successful status lookup
can still show a running job. Search as above to save the first revision,
then run `wiki contribute workshop examples/schedule-update.txt` and wait
using the new job ID. See [status exit codes](cli-reference.md#wiki-status)
and [more cases to try](../examples/acceptance.md).
