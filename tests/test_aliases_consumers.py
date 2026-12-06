"""Synthetic Drive/Inbox consumers keep stable folders and retained dirty bytes."""

import os

import pytest
from test_drive import agent as agent
from test_drive import drive_service as drive_service
from test_drive import drive_settings as drive_settings
from test_drive import view

from wiki_hub.service import Denied

pytestmark = pytest.mark.skipif(not hasattr(os, 'setxattr'), reason='Linux ACL support is required')


async def test_preferred_name_keeps_drive_inodes_inbox_consent_and_revoked_folders(drive_service, agent,
                                                                                 drive_settings):
    service = drive_service
    await service.create('owner', 'atlas', 'Atlas')
    await service.add_drive_device('owner', 'Synthetic workstation')
    await service.refresh_drive('atlas')
    folder = view(drive_settings, service, 'owner') / 'atlas'
    path = folder / 'wiki/index.md'
    path.write_text('# Unsaved local change\n')
    inode = path.stat().st_ino
    before = await service.inbox('owner')
    dropfolder = service.drive.inbox / before['folder'] / 'atlas'
    dropfolder.mkdir()
    retained = dropfolder / 'offline.txt'
    retained.write_bytes(b'Retained consent belongs to atlas')
    await service.short_name('owner', 'atlas', short_name='notes', expected_short_name='atlas', expected_name_version=0)
    after = await service.inbox('owner')
    assert before['folder'] == after['folder'] and after['wikis'] == ['atlas']
    assert [row['slug'] for row in after['wiki_details']] == ['atlas']
    assert retained.read_bytes() == b'Retained consent belongs to atlas'
    assert path.stat().st_ino == inode and path.read_text() == '# Unsaved local change\n'
    assert not (folder.parent / 'notes').exists()
    status = await service.drive_status('owner')
    assert status['wikis'][0]['folder'] == status['wikis'][0]['slug'] == 'atlas'
    await service.wiki_settings('owner', 'notes', False)
    with pytest.raises(Denied):
        await service.clone('owner', 'notes')
    # Existing inbox bytes are retained; alias metadata never routes them elsewhere.
    assert retained.read_bytes() == b'Retained consent belongs to atlas'
    assert not (dropfolder.parent / 'notes').exists()


async def test_archive_reopen_preserves_all_names_version_and_original_repository(drive_service, agent):
    service = drive_service
    await service.create('owner', 'atlas', 'Atlas')
    await service.short_name('owner', 'atlas', short_name='notes', expected_short_name='atlas', expected_name_version=0)
    repository = service.state.wiki('atlas')['repo_id']
    await service.archive('owner', 'notes', True)
    assert (await service.short_name('owner', 'notes'))['name_version'] == 1
    with pytest.raises(Denied):
        await service.pages('owner', 'notes')
    await service.archive('owner', 'notes', False)
    assert (await service.pages('owner', 'notes'))['wiki'] == 'atlas'
    assert service.state.wiki('atlas')['repo_id'] == repository
    assert (await service.short_name('owner', 'atlas'))['short_name'] == 'notes'
