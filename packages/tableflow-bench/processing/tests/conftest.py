"""Test metadata stays with the Processing suite."""


def pytest_configure(config):
    config.addinivalue_line('markers', 'integration: requires desktop Excel or an installed external agent CLI')
    config.addinivalue_line('markers', 'dataset: requires an explicitly configured external dataset')
