"""Separate the user profile, behaviour cards, and approved dataset lock."""
import json
import importlib
from pathlib import Path


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value, *, compact=False):
    options = {'separators': (',', ':')} if compact else {'indent': 2}
    Path(path).write_text(json.dumps(value, ensure_ascii=False, **options)+'\n', encoding='utf-8')


def split(config, directory):
    directory = Path(directory)
    if (directory/'profile.json').exists() or (directory/'datasets.lock.json').exists():
        raise ValueError('profile or dataset lock already exists')
    source = read(config)
    cards = source['behaviour_card']
    directory.mkdir(parents=True, exist_ok=True)
    card_dir = directory/'behaviour'
    card_dir.mkdir(exist_ok=True)
    files = {}
    for year, annual in cards.items():
        if year == 'by_state':
            continue
        path = card_dir/f'{year}.json'
        if path.exists():
            raise ValueError('behaviour card already exists: '+str(path))
        write(path, {'annual': annual, 'by_state': cards.get('by_state', {}).get(year)})
        files[year] = str(path.relative_to(directory))
    profile = {k: v for k, v in source.items() if k not in ('datasets', 'behaviour_card', 'components')}
    profile['behaviour_card_files'] = files
    write(directory/'profile.json', profile)
    write(directory/'datasets.lock.json', source['datasets'], compact=True)
    return profile


def load(directory, *, selection_only=False):
    directory = Path(directory)
    profile = read(directory/'profile.json')
    if selection_only:
        profile.pop('stage', None)
    profile.pop('flow_adapter', None)
    profile.pop('config_evaluator', None)
    files = profile.pop('behaviour_card_files')
    cards, by_state = {}, {}
    for year, name in files.items():
        if selection_only and str(year) not in set(map(str, profile['selection_years'])):
            continue
        path = (directory/name).resolve()
        if not path.is_relative_to(directory.resolve()):
            raise ValueError('behaviour card outside profile directory')
        card = read(path)
        cards[year] = card['annual']
        if card['by_state'] is not None:
            by_state[year] = card['by_state']
    if by_state:
        cards['by_state'] = by_state
    profile['behaviour_card'] = cards
    profile['datasets'] = read(directory/'datasets.lock.json')
    return profile


def adapter(directory):
    name = read(Path(directory)/'profile.json').get('flow_adapter')
    if not isinstance(name, str) or not name.startswith('studies.') or not all(
            part.isidentifier() for part in name.split('.')):
        raise ValueError('profile requires a registered studies adapter')
    return importlib.import_module(name)


def evaluator(directory):
    name = read(Path(directory)/'profile.json').get('config_evaluator')
    if not isinstance(name, str) or not name:
        raise ValueError('profile has no configuration evaluator')
    return name
