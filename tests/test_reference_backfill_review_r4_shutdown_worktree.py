"""Round-4 probe (synthetic): server stop while a backfill file's worktree is being created."""
import asyncio
import threading

from test_reference_backfill import accept


async def test_shutdown_during_worktree_creation_cleans_child_worktree(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {f"raw/archive/legacy-{i}.txt": f"Synthetic note {i}.".encode() for i in range(3)})
    worktree, created = service.git.worktree, threading.Event()

    def slow_worktree(wiki, job_id):
        result = worktree(wiki, job_id)
        created.set()
        threading.Event().wait(1.0)  # A large wiki's checkout takes this long or longer.
        return result

    service.git.worktree = slow_worktree
    await service.maintain("owner", "starter", "Backfill.", "stop-at-checkout", True)
    while not created.is_set():
        await asyncio.sleep(0.02)
    await service.shutdown()
    print("\nJOBS", sorted((j["kind"], j["status"]) for j in service.state.jobs("starter")))
    left = sorted(p.name for p in service.settings.workspace_dir.iterdir())
    print("AFTER STOP workspaces:", left)
    assert not left
