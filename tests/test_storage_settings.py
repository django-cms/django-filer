import importlib.util
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, override_settings

from filer import settings as filer_settings


DEFAULT_BACKEND = 'django.core.files.storage.FileSystemStorage'
PUBLIC_BACKEND = 'filer.storage.PublicFileSystemStorage'
PRIVATE_BACKEND = 'filer.storage.PrivateFileSystemStorage'


class RequiredOptionStorage(FileSystemStorage):
    """A local storage backend that requires a configuration option."""

    def __init__(self, *, container_name, **kwargs):
        self.container_name = container_name
        super().__init__(**kwargs)


class StorageSettingsTests(SimpleTestCase):
    """Regression tests for storage options inheritance (#1534)."""

    def setUp(self):
        super().setUp()

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        self.root = Path(directory.name).resolve()
        self.media_root = self.root / 'media'

        self.default_options = {
            'location': str(self.root / 'configured'),
            'base_url': '/configured/',
            'file_permissions_mode': 0o640,
        }

    @contextmanager
    def configured_filer(
        self,
        filer_storages=None,
        default_backend=DEFAULT_BACKEND,
        default_options=None,
        compatibility_mode=False,
    ):
        if filer_storages is None:
            filer_storages = {}

        if default_options is None:
            default_options = self.default_options

        storages = {
            'default': {
                'BACKEND': default_backend,
                'OPTIONS': deepcopy(default_options),
            },
            'staticfiles': {
                'BACKEND': (
                    'django.contrib.staticfiles.storage.StaticFilesStorage'
                ),
            },
        }

        original_storages = deepcopy(storages)
        original_filer_storages = deepcopy(filer_storages)

        with override_settings(
            STORAGES=storages,
            FILER_STORAGES=filer_storages,
            FILER_0_8_COMPATIBILITY_MODE=compatibility_mode,
            MEDIA_ROOT=str(self.media_root),
            MEDIA_URL='/media/',
            FILE_UPLOAD_PERMISSIONS=0o644,
        ):
            # Load an isolated settings module without replacing
            # storage objects used by other tests.
            spec = importlib.util.spec_from_file_location(
                'filer._test_storage_settings',
                filer_settings.__file__,
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            self.assertEqual(storages, original_storages)
            self.assertEqual(
                filer_storages,
                original_filer_storages,
            )

            yield module

            self.assertEqual(storages, original_storages)
            self.assertEqual(
                filer_storages,
                original_filer_storages,
            )

    # Test 1: Inherit Django's default storage options.
    def test_inherits_default_storage_options(self):
        with self.configured_filer() as config:
            for storage_type, storage in (
                ('main', config.FILER_PUBLICMEDIA_STORAGE),
                (
                    'thumbnails',
                    config.FILER_PUBLICMEDIA_THUMBNAIL_STORAGE,
                ),
            ):
                with self.subTest(storage_type=storage_type):
                    self.assertEqual(
                        config.FILER_STORAGES['public'][storage_type]['OPTIONS'],
                        self.default_options,
                    )
                    self.assertEqual(
                        storage.location,
                        self.default_options['location'],
                    )
                    self.assertEqual(
                        storage.base_url,
                        self.default_options['base_url'],
                    )
                    self.assertEqual(
                        storage.file_permissions_mode,
                        0o640,
                    )

    # Test 2: Inherit options when the default backend is explicit.
    def test_explicit_default_backend_inherits_options(self):
        with self.configured_filer({
            'public': {
                'main': {'ENGINE': DEFAULT_BACKEND},
            },
        }) as config:
            self.assertEqual(
                config.FILER_STORAGES['public']['main']['OPTIONS'],
                self.default_options,
            )

    # Test 3: Explicit options replace inherited options.
    def test_explicit_options_replace_defaults(self):
        options = {'base_url': '/custom-filer/'}

        for entry in (
            {'OPTIONS': options},
            {
                'ENGINE': DEFAULT_BACKEND,
                'OPTIONS': options,
            },
        ):
            with self.subTest(entry=entry):
                with self.configured_filer({
                    'public': {'main': entry},
                }) as config:
                    self.assertEqual(
                        config.FILER_STORAGES['public']['main']['OPTIONS'],
                        options,
                    )

                    storage = config.FILER_PUBLICMEDIA_STORAGE

                    self.assertEqual(
                        storage.base_url,
                        '/custom-filer/',
                    )
                    self.assertEqual(
                        storage.location,
                        str(self.media_root),
                    )
                    self.assertEqual(
                        storage.file_permissions_mode,
                        0o644,
                    )

    # Test 4: An explicit empty dictionary disables inheritance.
    def test_explicit_empty_options(self):
        with self.configured_filer({
            'public': {
                'main': {'OPTIONS': {}},
                'thumbnails': {
                    'ENGINE': DEFAULT_BACKEND,
                    'OPTIONS': {},
                },
            },
        }) as config:
            for storage_type, storage in (
                ('main', config.FILER_PUBLICMEDIA_STORAGE),
                (
                    'thumbnails',
                    config.FILER_PUBLICMEDIA_THUMBNAIL_STORAGE,
                ),
            ):
                with self.subTest(storage_type=storage_type):
                    self.assertEqual(
                        config.FILER_STORAGES['public'][storage_type]['OPTIONS'],
                        {},
                    )
                    self.assertEqual(
                        storage.location,
                        str(self.media_root),
                    )
                    self.assertEqual(storage.base_url, '/media/')

    # Test 5: Different backends must not inherit Django's options.
    def test_different_backend_does_not_inherit_options(self):
        with self.configured_filer({
            'public': {
                'main': {'ENGINE': PUBLIC_BACKEND},
            },
        }) as config:
            self.assertEqual(
                config.FILER_STORAGES['public']['main']['OPTIONS'],
                {},
            )
            self.assertEqual(
                config.FILER_PUBLICMEDIA_STORAGE.location,
                str(self.media_root),
            )

    # Test 6: Support a default backend with empty options.
    def test_default_backend_with_no_options(self):
        with self.configured_filer(default_options={}) as config:
            self.assertEqual(
                config.FILER_STORAGES['public']['main']['OPTIONS'],
                {},
            )
            self.assertEqual(
                config.FILER_PUBLICMEDIA_STORAGE.location,
                str(self.media_root),
            )

    # Test 7: Reproduce the required cloud-storage option problem
    # using a local backend without cloud services or credentials.
    def test_required_backend_option_is_inherited(self):
        backend = f'{__name__}.RequiredOptionStorage'

        options = {
            **self.default_options,
            'container_name': 'test-container',
        }

        with self.configured_filer(
            default_backend=backend,
            default_options=options,
        ) as config:
            for storage in (
                config.FILER_PUBLICMEDIA_STORAGE,
                config.FILER_PUBLICMEDIA_THUMBNAIL_STORAGE,
            ):
                with self.subTest(storage=storage):
                    self.assertEqual(
                        storage.container_name,
                        'test-container',
                    )

    # Test 8: Preserve implicit private storage defaults.
    def test_private_storage_preserves_default_options(self):
        with self.configured_filer() as config:
            self.assert_private_storage_defaults(config)

    # Test 9: Preserve defaults for an explicit private backend.
    def test_explicit_private_backend_preserves_defaults(self):
        with self.configured_filer({
            'private': {
                'main': {'ENGINE': PRIVATE_BACKEND},
                'thumbnails': {'ENGINE': PRIVATE_BACKEND},
            },
        }) as config:
            self.assert_private_storage_defaults(config)

    # Test 10: Preserve private defaults when the backends match.
    def test_matching_default_backend_preserves_private_options(self):
        with self.configured_filer(
            default_backend=PRIVATE_BACKEND,
        ) as config:
            self.assert_private_storage_defaults(config)

    # Test 11: Verify consistent inheritance in compatibility mode.
    def test_compatibility_mode_inherits_options(self):
        with self.configured_filer(
            compatibility_mode=True,
        ) as config:
            for visibility in ('public', 'private'):
                for storage_type in ('main', 'thumbnails'):
                    with self.subTest(
                        visibility=visibility,
                        storage_type=storage_type,
                    ):
                        self.assertEqual(
                            config.FILER_STORAGES[visibility][storage_type]['OPTIONS'],
                            self.default_options,
                        )

    # Test 12: Storage entries must not share mutable option dictionaries.
    def test_options_are_not_shared_between_storages(self):
        with self.configured_filer() as config:
            main_options = (
                config.FILER_STORAGES['public']['main']['OPTIONS']
            )
            thumbnail_options = (
                config.FILER_STORAGES['public']['thumbnails']['OPTIONS']
            )

            self.assertIsNot(main_options, thumbnail_options)

            main_options['base_url'] = '/changed/'

            self.assertEqual(
                thumbnail_options['base_url'],
                '/configured/',
            )

    # Test 13: Verify actual file saving and reading.
    def test_public_file_is_saved_to_inherited_location(self):
        with self.configured_filer() as config:
            storage = config.FILER_PUBLICMEDIA_STORAGE
            payload = b'Storage inheritance regression test'

            name = storage.save(
                'example.txt',
                ContentFile(payload),
            )

            expected_path = (
                Path(self.default_options['location']) / name
            )

            self.assertTrue(expected_path.is_file())

            with storage.open(name, 'rb') as saved_file:
                self.assertEqual(saved_file.read(), payload)

            self.assertFalse(
                (self.media_root / name).exists()
            )

    def test_existing_file_keeps_its_name_after_storage_migration(self):
        with self.configured_filer({'public': {'main': {'OPTIONS': {}}}}) as old:
            name = old.FILER_PUBLICMEDIA_STORAGE.save(
                'filer_public/a.txt', ContentFile(b'existing file'),
            )

        with self.configured_filer() as new:
            storage = new.FILER_PUBLICMEDIA_STORAGE
            self.assertFalse(storage.exists(name))
            with (self.media_root / name).open('rb') as source:
                self.assertEqual(storage.save(name, source), name)
            with storage.open(name) as migrated:
                self.assertEqual(migrated.read(), b'existing file')

    def assert_private_storage_defaults(self, config):
        for storage, directory in (
            (
                config.FILER_PRIVATEMEDIA_STORAGE,
                'filer_private',
            ),
            (
                config.FILER_PRIVATEMEDIA_THUMBNAIL_STORAGE,
                'filer_private_thumbnails',
            ),
        ):
            with self.subTest(directory=directory):
                self.assertEqual(
                    storage.location,
                    str(self.root / 'smedia' / directory),
                )
                self.assertEqual(
                    storage.base_url,
                    f'/smedia/{directory}/',
                )
                self.assertTrue(storage.is_secure)
