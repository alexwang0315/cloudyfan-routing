"""How many photos one batch from the album may have (ADR 0055): HCA may lower the page's own 10 for a household
through `limits["album.batch"]` on its settings, never raise it; anything else leaves 10."""
import json
import re
import shutil
import subprocess

import pytest

from cloudyfami_portal.http_link import HOME

PAGE = HOME.read_text(encoding='utf-8')
READER = re.search(r'^const ALBUM_MAX = .*?^function albumBatch\(limits\) \{.*?^\}$', PAGE, re.M | re.S)


def album_batch(*limits):
    script = READER.group(0) + '\nconsole.log(JSON.stringify(JSON.parse(process.argv[1]).map(albumBatch)));'
    done = subprocess.run(['node', '-e', script, json.dumps(limits)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which('node') is None, reason="node runs the page's own reader")
def test_hca_may_lower_the_batch_but_not_raise_it():
    none, five, zero, words, twenty = album_batch(
        None, {'album.batch': 5}, {'album.batch': 0}, {'album.batch': '5'}, {'album.batch': 20})
    assert (none, five, zero, words, twenty) == (10, 5, 10, 10, 10)
    assert album_batch({}, [], '5', {'album.batch': 2.5}, {'album.batch': -3}, {'album.batch': 1}, {'album.batch': 10}) \
        == [10, 10, 10, 10, 10, 1, 10]
