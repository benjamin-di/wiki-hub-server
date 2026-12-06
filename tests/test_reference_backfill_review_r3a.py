"""Round-3 adversarial repros (synthetic data only)."""

from test_reference_backfill import accept, finish, forbidden_model

from wiki_hub.gitstore import ContentError


async def test_non_utf8_reference_name_breaks_inventory(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {
        "raw/legacy.txt": b"The synthetic boiler code is B-55.",
        "reference/old-caf\udce9.txt": b"Unrelated synthetic notes about the garden.\n",
    })
    service.runner = forbidden_model
    found = await service.search("owner", "starter", "garden OR boiler")
    print("SEARCH", found.get("results"))
    try:
        await service.read_page("owner", "starter", "raw/legacy.txt")
    except Exception as exc:
        print("READ", type(exc).__name__, exc)
    job = await service.maintain("owner", "starter", "Backfill.", "bad-ref-name", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    print("PARENT", result["status"], result["error"], result["backfill"])
    assert result["backfill"] == {"total": 1, "completed": 1}


async def test_raw_read_does_not_read_generated_references(service):
    await service.create("owner", "starter", "Starter")
    files = {}
    for i in range(50):
        job = f"{i:032x}"
        files[f"raw/{job}-doc{i}.txt"] = f"Synthetic original {i}\n".encode()
        files[f"reference/{job}.txt"] = f"Source: raw/{job}-doc{i}.txt\n\nSynthetic text {i}\n".encode()
    files["reference/archived.txt"] = b"Source: raw/legacy.txt\n\nSynthetic legacy text\n"
    files["raw/legacy.txt"] = b"Synthetic legacy original\n"
    accept(service, files)
    requested = []
    texts = service.git.texts

    def record(repo, paths, revision):
        requested.extend(paths)
        return texts(repo, paths, revision)

    service.git.texts = record
    for path, reference in ((f"raw/{7:032x}-doc7.txt", f"reference/{7:032x}.txt"),
                            ("raw/legacy.txt", "reference/archived.txt")):
        try:
            await service.read_page("owner", "starter", path)
        except ContentError as exc:
            assert reference in str(exc)
    assert set(requested) == {"reference/archived.txt"}
