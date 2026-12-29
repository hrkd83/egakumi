"""合成した Git オブジェクトで Broker の cm.py 限定更新を検証する。"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from deployment.helpers import credential_image as image


CM = 'credential_broker/cm.py'
APP = 'apps/credential-broker'


class BrokerImageSourcesTests(unittest.TestCase):
    @classmethod
    def git(cls, *args, data=None):
        result = subprocess.run(['git', '-c', 'core.autocrlf=false', *args], cwd=cls.root, env=cls.env,
                                input=data, check=True, capture_output=True)
        return result.stdout.decode('ascii').strip()

    @classmethod
    def revision(cls, parent=None, changes=None):
        """一時リポジトリ内だけで履歴を組み立て、作業ファイルやブランチは動かさない。"""
        if parent:
            cls.git('read-tree', parent)
        for name, (mode, data) in (changes or {}).items():
            path = f'{APP}/{name}'
            if data is None:
                cls.git('update-index', '--force-remove', '--', path)
                continue
            oid = data if mode == '160000' else cls.git('hash-object', '-w', '--stdin', data=data)
            cls.git('update-index', '--add', '--cacheinfo', mode, oid, path)
        parents = ['-p', parent] if parent else []
        return cls.git('commit-tree', cls.git('write-tree'), *parents, '-m', 'Synthetic image fixture')

    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.app = cls.root / APP
        cls.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        cls.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='',
                       GIT_AUTHOR_NAME='Synthetic', GIT_AUTHOR_EMAIL='synthetic@example.invalid',
                       GIT_COMMITTER_NAME='Synthetic', GIT_COMMITTER_EMAIL='synthetic@example.invalid')
        cls.git('init', '--quiet', '--object-format=sha1')
        for name in ('Dockerfile', 'requirements.txt', 'credential_broker/app.py', CM, 'sql/001.sql',
                     'credential_broker/codex_models.json', 'credential_broker/codex_models.LICENSE.txt'):
            path = cls.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'original\n')
        cls.git('add', '--', APP)
        cls.previous = cls.revision()
        cls.old_hash = image.source_bundle(cls.root)[1]
        cls.target = cls.revision(cls.previous, {
            CM: ('100644', b'updated\n'), 'tests/test_cm.py': ('100644', b'new test\n')})
        (cls.app / CM).write_bytes(b'updated\r\n')
        cls.new_hash = image.source_bundle(cls.root)[1]
        cls.enterClassContext(mock.patch.object(image, 'REPOSITORY', cls.root))

    def test_cm_only_in_image_allows_test_changes_and_checkout_crlf(self):
        self.assertNotEqual(self.old_hash, self.new_hash)
        self.assertEqual(image.cm_update_sources(self.previous, self.target), (self.old_hash, self.new_hash))

    def test_invalid_ids_never_reach_git(self):
        with mock.patch.object(image, '_git') as git:
            for value in ('main', 'A' * 40, 'a' * 39, 'a' * 41, 'a' * 40 + '\n', None, 1):
                for args in ((value, self.target), (self.previous, value)):
                    with self.subTest(args=args), self.assertRaises(ValueError):
                        image.cm_update_sources(*args)
            git.assert_not_called()

    def test_missing_noncommit_and_nonancestor(self):
        sibling = self.revision(self.previous, {CM: ('100644', b'other\n')})
        for previous in ('0' * 40, self.git('rev-parse', self.previous + '^{tree}'), sibling):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                image.cm_update_sources(previous, self.target)

    def test_errors_omit_underlying_git_and_checkout_details(self):
        for target, operation in ((subprocess, 'run'), (image, 'source_bundle')):
            with self.subTest(operation=operation), mock.patch.object(
                    target, operation, side_effect=OSError('synthetic-private-detail')):
                with self.assertRaises(ValueError) as caught:
                    image.cm_update_sources(self.previous, self.target)
                self.assertNotIn('synthetic-private-detail', str(caught.exception))

    def test_rejects_other_changed_added_or_removed_inputs_and_mode_changes(self):
        changes = {
            'Dockerfile': ('100644', b'different\n'),
            'requirements.txt': ('100644', b'different\n'),
            'sql/001.sql': ('100644', b'different\n'),
            'credential_broker/app.py': ('100644', b'different\n'),
            'credential_broker/new.py': ('100644', b'new\n'),
            'credential_broker/codex_models.json': ('100644', b'changed catalog\n'),
            'credential_broker/codex_models.LICENSE.txt': ('100644', b'changed license\n'),
            'sql/002.sql': ('100644', b'new\n'),
            CM: ('100755', b'updated\n'),
        }
        for name, change in changes.items():
            target = self.revision(self.target, {name: change})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Only'):
                image.cm_update_sources(self.previous, target)
        removed = self.revision(self.target, {'sql/001.sql': ('100644', None)})
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            image.cm_update_sources(self.previous, removed)

    def test_rejects_symlink_and_submodule_in_either_tree(self):
        for mode, data in (('120000', b'cm.py'), ('160000', self.previous)):
            bad = self.revision(self.previous, {'credential_broker/linked.py': (mode, data)})
            fixed = self.revision(bad, {'credential_broker/linked.py': ('100644', None),
                                        CM: ('100644', b'updated\n')})
            for args in ((self.previous, bad), (bad, fixed)):
                with self.subTest(mode=mode, args=args), self.assertRaisesRegex(ValueError, 'regular files'):
                    image.cm_update_sources(*args)

    def test_rejects_unchanged_cm_including_newline_only_change(self):
        crlf = self.revision(self.target, {CM: ('100644', b'updated\r\n')})
        for target in (self.target, crlf):
            with self.subTest(target=target), self.assertRaises(ValueError):
                image.cm_update_sources(self.target, target)

    def test_rejects_uncommitted_change_or_extra_build_file(self):
        for name in (CM, 'credential_broker/extra.py', 'sql/another.sql'):
            with self.subTest(name=name):
                path = self.app / name
                original = path.read_bytes() if path.exists() else None
                try:
                    path.write_bytes(b'uncommitted\n')
                    with self.assertRaisesRegex(ValueError, 'checkout'):
                        image.cm_update_sources(self.previous, self.target)
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)
