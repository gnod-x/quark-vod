"""Replay existing share inventories offline; never enumerate or write cloud media."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch
from urllib.parse import quote


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-db', type=Path, required=True)
    parser.add_argument('--diagnosis', type=Path, required=True)
    parser.add_argument('--drama-share-id', required=True)
    parser.add_argument('--partial-share-id', required=True)
    parser.add_argument('--variety-share-id', required=True)
    arguments = parser.parse_args()
    metadata = json.loads(arguments.diagnosis.read_text())
    identifiers = (arguments.drama_share_id, arguments.partial_share_id, arguments.variety_share_id)
    uri = 'file:' + quote(str(arguments.profile_db.resolve())) + '?mode=ro'
    with sqlite3.connect(uri, uri=True, timeout=2) as connection:
        inventories = {}
        for identifier in identifiers:
            row = connection.execute('SELECT profile FROM profiles WHERE pwd_id=?', (identifier,)).fetchone()
            if row is None:
                raise ValueError('required read-only inventory is unavailable')
            inventories[identifier] = json.loads(row[0])
    with tempfile.TemporaryDirectory(prefix='source-identity-replay-') as root:
        for key in list(os.environ):
            if key.startswith(('VOD_', 'QUARK_', 'TMDB_', 'AI_', 'OPENAI', 'JELLYFIN', 'HOMETHEATER_')):
                os.environ.pop(key)
        os.environ.update(VOD_BASE_DIR=root, VOD_DATA_DIR=root+'/data', AI_PARSE_ENABLED='0')
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        from quark_vod.engine.transfer.transfer import TransferService
        from quark_vod.infrastructure.http.request_context import request_context as _request_context
        transfer = TransferService(QuarkDrive(None))
        _request_context.profile_read_only = True
        with patch('urllib.request.urlopen', side_effect=AssertionError('network forbidden')):
            complete = inventories[arguments.drama_share_id]['files']
            exact = 0
            for episode in range(1, 77):
                rows = transfer.match_share_videos(complete, metadata['title'], 1, episode,
                                                   aliases=metadata['aliases'])
                exact += len(rows) == 1 and f'.E{episode:02}.' in rows[0]['name']
            partial = transfer.match_share_videos(inventories[arguments.partial_share_id]['files'],
                                                  metadata['title'], 1, 1, aliases=metadata['aliases'])
            remake = transfer.match_share_videos(complete, '甄嬛传(美版) (2015)', 1, 1,
                                                 aliases=metadata['aliases'])
            variety = 0
            samples = ((1, '第1期上', '20261020'), (2, '第1期下', '20261021'),
                       (11, '第6期上', '20261124'), (12, '第6期下', '20261125'),
                       (13, '第7期上', '20261201'), (14, '第7期下', '20261202'))
            for episode, label, aired in samples:
                rows = transfer.match_share_videos(inventories[arguments.variety_share_id]['files'],
                    '偏爱之恋 (2025)', 2, episode, episode_title=label, aired=aired)
                variety += len(rows) == 1 and label in rows[0]['name']
    report = {'zhenhuan_targets': 76, 'zhenhuan_exact_matches': exact,
              'five_file_share_e01_matches': len(partial), '2015_remake_matches': len(remake),
              'variety_samples': len(samples), 'variety_exact_matches': variety,
              'cloud_writes': 0, 'network_calls': 0, 'schema_migration': False}
    print(json.dumps(report))
    assert exact == 76 and not partial and not remake and variety == len(samples), report


if __name__ == '__main__':
    main()
