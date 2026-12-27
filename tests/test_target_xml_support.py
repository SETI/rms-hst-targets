##########################################################################################
# tests/test_target_xml_support.py
##########################################################################################
"""Tests for targets.target_xml_support: filling in the PDS-context fields (title, LID,
parent, alt_titles, description) of a target dictionary produced by the identification
code.
"""

import copy
import pathlib
from typing import Any

import pytest

from targets import target_xml_cache_support, target_xml_support
from targets.cometdb import comet_lookup
from targets.standard_bodies import STANDARD_BODY_DICT
from targets.target_xml_support import _complete_target, _lid_tail, get_target_xml_path
from targets.targettype import TargetType


def _fake_find_xml_dict(body: dict[str, Any]) -> dict[str, Any] | None:
    """Stand-in for find_xml_dict: returns the '_xml' marker a test attached to a body's
    dict (simulating an existing context product), or None when there is none."""

    return body.get('_xml')

# An existing context product with two aliases (AliasA, AliasB) and a "none" description.
_EXISTING_XML = """<?xml version='1.0' encoding='UTF-8'?>
<Product_Context xmlns="http://pds.nasa.gov/pds4/pds/v1">
  <Identification_Area>
    <logical_identifier>urn:nasa:pds:context:target:asteroid.9999_testbody</logical_identifier>
    <version_id>1.1</version_id>
    <title>9999 Testbody</title>
    <information_model_version>1.22.0.0</information_model_version>
    <product_class>Product_Context</product_class>
    <Alias_List>
      <Alias><alternate_title>AliasA</alternate_title></Alias>
      <Alias><alternate_title>AliasB</alternate_title></Alias>
    </Alias_List>
    <Modification_History>
      <Modification_Detail>
        <modification_date>2025-04-24</modification_date>
        <version_id>1.1</version_id>
        <description>Updated schema version.</description>
      </Modification_Detail>
    </Modification_History>
  </Identification_Area>
  <Target>
    <name>9999 Testbody</name>
    <type>Asteroid</type>
    <description>none</description>
  </Target>
</Product_Context>
"""


def _body(key: str) -> dict[str, Any]:
    """A private, deep copy of one standard-body dictionary, safe to modify."""

    body: dict[str, Any] = copy.deepcopy(STANDARD_BODY_DICT[key])
    return body


def _install_existing_product(tmp_path: pathlib.Path,
                              monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Set up a monkeypatched committed cache holding _EXISTING_XML; return its path."""

    primary = tmp_path / 'primary'
    primary.mkdir()
    (primary / 'asteroid.9999_testbody_1.1.xml').write_text(_EXISTING_XML)
    monkeypatch.setattr(target_xml_cache_support, '_TARGET_XML_CACHE', primary)
    monkeypatch.setattr(target_xml_cache_support, '_TARGET_XML_LOOKUP', None)
    target_xml_cache_support._update_target_cache(offline=True, warn_on_duplicates=False)
    return primary


def _asteroid_body(alt_titles: list[str]) -> dict[str, Any]:
    return {'lid': 'urn:nasa:pds:context:target:asteroid.9999_testbody',
            'lid_tail': 'asteroid.9999_testbody', 'title': '9999 Testbody',
            'alt_titles': alt_titles, 'ttype': TargetType.ASTEROID, 'description': []}


def test_get_target_xml_path_updates_when_body_adds_an_alias(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: a body whose aliases are a superset of the file's (a new alias to add,
    # none removed) must route to update_target_xml_dict and return the new path. The old
    # routing keyed on old_alts - new_alts, so it returned None and dropped the alias.
    _install_existing_product(tmp_path, monkeypatch)
    overlay = tmp_path / 'overlay'
    body = _asteroid_body(['AliasA', 'AliasB', 'AliasC'])    # AliasC is new
    with target_xml_cache_support.use_local_xml_dir(overlay):
        path = get_target_xml_path(body)
        assert path == overlay / 'asteroid.9999_testbody_1.2_local.xml'
        parsed = target_xml_cache_support._read_target_xml_dict(path)
        assert 'AliasC' in parsed['alt_titles']


def test_get_target_xml_path_no_op_when_nothing_to_add(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing to add (the body's aliases are already present, even when the file has extras
    # the body lacks): the existing file is returned unchanged -- no pointless new version.
    primary = _install_existing_product(tmp_path, monkeypatch)
    existing = primary / 'asteroid.9999_testbody_1.1.xml'
    overlay = tmp_path / 'overlay'
    with target_xml_cache_support.use_local_xml_dir(overlay):
        assert get_target_xml_path(_asteroid_body(['AliasA', 'AliasB'])) == existing
        assert get_target_xml_path(_asteroid_body(['AliasA'])) == existing


def test_complete_target_planet() -> None:
    # A planet is not parent-prefixed: its system ("planet_system") must never appear in
    # the LID of anything but a planetary_system target.
    target = _complete_target(_body('Uranus'))
    assert target['type_name'] == 'Planet'
    assert target['title'] == 'Uranus'
    assert target['lid_tail'] == 'planet.uranus'
    assert target['lid'] == 'urn:nasa:pds:context:target:planet.uranus'
    assert '_system' not in target['lid_tail']
    assert target['parent']['name'] == 'Uranus System'   # set, but not used in the LID
    assert 'NAIF ID 799' in target['alt_titles']
    # A planet's parent is its planetary system, so no parent-description is generated.
    assert target['description'] == []


def test_complete_target_satellite() -> None:
    target = _complete_target(_body('Io'))
    assert target['type_name'] == 'Satellite'
    assert target['ttype'] == TargetType.SATELLITE
    assert target['lid_tail'] == 'satellite.jupiter.io'
    assert target['parent']['name'] == 'Jupiter'
    assert 'NAIF ID 501' in target['alt_titles']


def test_complete_target_ring() -> None:
    target = _complete_target(_body('Saturn Rings'))
    assert target['type_name'] == 'Ring'
    assert target['lid_tail'] == 'ring.saturn.rings'
    assert target['parent']['name'] == 'Saturn'
    assert target['description'] == []


def test_complete_target_trans_neptunian_object() -> None:
    # _complete_target fills the PDS fields of an already-categorized minor planet; the
    # identification core categorizes minor planets, _complete_target no longer does. A TNO
    # has no parent and description "none".
    tno = {'name': '', 'full_name': '1999 XY99', 'desig': '1999 XY99',
           'aliases': [], 'mnum': '', 'ttype': TargetType.TRANS_NEPTUNIAN_OBJECT,
           'parent_key': ''}
    target = _complete_target(tno)
    assert target['type_name'] == 'Trans-Neptunian Object'
    assert target['title'] == '1999 XY99'
    assert target['lid_tail'] == 'trans-neptunian_object.1999_xy99'
    assert target['parent'] is None
    assert target['description'] == []


def test_complete_target_alt_titles_from_number_and_naif() -> None:
    asteroid = {'name': 'Fake', 'full_name': '99999 Fake', 'aliases': ['Alias A'],
                'mnum': '99999', 'naif_id': 2099999, 'ttype': TargetType.ASTEROID,
                'parent_key': ''}
    target = _complete_target(asteroid)
    assert target['alt_titles'] == ['Alias A', 'Minor Planet 99999', 'NAIF ID 2099999']
    assert target['lid_tail'] == 'asteroid.99999_fake'


def test_complete_target_respects_existing_description() -> None:
    body = _body('Io')
    body['description'] = ['preset']
    assert _complete_target(body)['description'] == ['preset']


def test_complete_target_comet_fragment_cataloged_parent(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A comet fragment whose parent comet already has a context product: the LID of the
    # primary is taken from that product, and the parent's NAIF ID adds a final line.
    parent = {'full_name': 'D/1993 F2 (Shoemaker-Levy 9)', 'ttype': TargetType.COMET,
              'naif_id': 1000130, '_xml': {'lid_tail': 'comet.d1993_f2'}}
    monkeypatch.setattr(target_xml_support, 'comet_lookup', lambda: {'SL9': parent})
    monkeypatch.setattr(target_xml_support, 'find_xml_dict', _fake_find_xml_dict)

    target = _complete_target({'full_name': 'D/1993 F2-A', 'ttype': TargetType.COMET,
                               'parent_key': 'SL9', 'aliases': []})
    assert target['description'] == [
        'Fragment of: D/1993 F2 (Shoemaker-Levy 9);',
        'LID of primary: comet.d1993_f2;',
        'NAIF ID of primary: 1000130;',
    ]


def test_complete_target_comet_fragment_uncataloged_parent(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A comet fragment whose parent has no context product yet: the LID of the primary
    # falls back to the derived LID, and a zero NAIF ID adds no line.
    # The parent_key must not collide with a STANDARD_BODY_LOOKUP name (e.g. "ATLAS", a
    # Saturn moon), which is consulted before comet_lookup().
    parent = {'full_name': 'C/2019 Y4 (ATLAS)', 'ttype': TargetType.COMET, 'naif_id': 0}
    monkeypatch.setattr(target_xml_support, 'comet_lookup', lambda: {'C2019Y4': parent})
    monkeypatch.setattr(target_xml_support, 'find_xml_dict', _fake_find_xml_dict)

    target = _complete_target({'full_name': 'C/2019 Y4-A', 'ttype': TargetType.COMET,
                               'parent_key': 'C2019Y4', 'aliases': []})
    assert target['description'] == [
        'Fragment of: C/2019 Y4 (ATLAS);',
        'LID of primary: comet.c2019_y4_atlas;',
    ]


def test_complete_target_parent_comet_all_fragments_uncataloged(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A parent comet whose fragments are neither cataloged nor NAIF-numbered collapses to a
    # single summary line naming each fragment.
    fragments = {'F-A': {'fragment': 'A', 'naif_id': 0},
                 'F-B': {'fragment': 'B', 'naif_id': 0}}
    monkeypatch.setattr(target_xml_support, 'comet_lookup', lambda: fragments)
    monkeypatch.setattr(target_xml_support, 'find_xml_dict', _fake_find_xml_dict)

    target = _complete_target({'full_name': 'D/1993 F2', 'ttype': TargetType.COMET,
                               'parent_key': '', 'fragment_keys': ['F-A', 'F-B'],
                               'aliases': []})
    assert target['description'] == ['Cometary fragments: A, B']


def test_complete_target_parent_comet_mixed_fragments(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A parent comet with every kind of fragment: cataloged + NAIF-numbered, cataloged
    # only, NAIF-numbered only, and one neither (which lands in "Additional fragments").
    fragments = {
        'F-A': {'fragment': 'A', 'naif_id': 1000131,
                '_xml': {'lid_tail': 'comet.d1993_f2_a'}},
        'F-B': {'fragment': 'B', 'naif_id': 0,
                '_xml': {'lid_tail': 'comet.d1993_f2_b'}},
        'F-C': {'fragment': 'C', 'naif_id': 1000133},
        'F-D': {'fragment': 'D', 'naif_id': 0},
    }
    monkeypatch.setattr(target_xml_support, 'comet_lookup', lambda: fragments)
    monkeypatch.setattr(target_xml_support, 'find_xml_dict', _fake_find_xml_dict)

    target = _complete_target({'full_name': 'D/1993 F2', 'ttype': TargetType.COMET,
                               'parent_key': '',
                               'fragment_keys': ['F-A', 'F-B', 'F-C', 'F-D'],
                               'aliases': []})
    assert target['description'] == [
        'Cometary fragments:',
        'A: LID = comet.d1993_f2_a; NAIF ID = 1000131',
        'B: LID = comet.d1993_f2_b',
        'C: NAIF ID = 1000133',
        'Additional fragments: D',
    ]


def test_lid_tail_comet_variants() -> None:
    # A numbered comet: "1P/Halley" -> slash to space to underscore, with the type prefix.
    assert _lid_tail({'full_name': '1P/Halley', 'ttype': TargetType.COMET}) \
        == 'comet.1p_halley'
    # A provisional comet: the slash after the leading letter is dropped.
    assert _lid_tail({'full_name': 'C/2007 N3', 'ttype': TargetType.COMET}) \
        == 'comet.c2007_n3'


def test_lid_tail_provisional_satellite() -> None:
    # A satellite's LID comes from the "lid_name" that `standard_bodies` composes, which
    # carries the primary's prefix; "S/2003 J 5" has its slashes and spaces stripped.
    target = STANDARD_BODY_DICT['S/2010 J 1']
    assert target['lid_name'] == 'Jupiter.S2010J1'
    assert _lid_tail(target) == 'satellite.jupiter.s2010j1'

    # A moon of a minor planet is prefixed by the primary's full_name, number included.
    assert _lid_tail(STANDARD_BODY_DICT['Weywot']) == 'satellite.50000_quaoar.weywot'
    assert _lid_tail(STANDARD_BODY_DICT['Charon']) == 'satellite.134340_pluto.charon'


def test_pluto_names() -> None:
    # Pluto is named like a planet, matching the "Pluto" alternate title of its context
    # product, but its LIDs and those of its moons and rings keep the minor planet number.
    pluto = STANDARD_BODY_DICT['Pluto']
    assert pluto['full_name'] == 'Pluto'
    assert '134340 Pluto' in pluto['aliases']
    assert _lid_tail(pluto) == 'dwarf_planet.134340_pluto'
    assert _lid_tail(STANDARD_BODY_DICT['Pluto Rings']) == 'ring.134340_pluto.rings'

    charon = STANDARD_BODY_DICT['Charon']
    assert charon['full_name'] == 'Charon'
    assert '134340 Pluto I (Charon)' in charon['aliases']

    # Other dwarf planets keep their numbers
    assert STANDARD_BODY_DICT['Eris']['full_name'] == '136199 Eris'

def _fake_registered(products: dict[str, dict[str, Any]]) -> Any:
    """Stand-in for _registered_xml_dict over the given products, keyed by LID tail."""

    def fake(lid_tail: str) -> dict[str, Any] | None:
        return products.get(lid_tail)
    return fake


def test_complete_target_title_from_registered_product(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A registered product that accepts neither full_name as a name supplies the title, and
    # full_name moves to the front of the alternate titles. The registered title is not
    # repeated among the alternate titles.
    product = {'title': '73P/Schwassmann-Wachmann 3 B', 'alt_titles': ['NAIF ID 1000320']}
    monkeypatch.setattr(target_xml_support, '_registered_xml_dict',
                        _fake_registered({'comet.73p_schwassmann-wachmann_3-b': product}))

    target = _complete_target({'full_name': '73P/Schwassmann-Wachmann 3-B',
                               'ttype': TargetType.COMET, 'parent_key': '',
                               'aliases': ['73P/Schwassmann-Wachmann 3 B', 'Alias'],
                               'description': []})
    assert target['title'] == '73P/Schwassmann-Wachmann 3 B'
    assert target['alt_titles'] == ['73P/Schwassmann-Wachmann 3-B', 'Alias']
    assert target['lid_tail'] == 'comet.73p_schwassmann-wachmann_3-b'

    # Completing the same dictionary again, as happens to the shared dictionaries of a
    # lookup, changes nothing.
    before = copy.deepcopy(target)
    assert _complete_target(target) == before


@pytest.mark.parametrize('products', [
    {},                                                                  # not registered
    {'asteroid.99999_fake': {'title': '99999 Fake', 'alt_titles': []}},  # same title
    {'asteroid.99999_fake': {'title': '(99999) Fake', 'alt_titles': ['99999 Fake']}},
])
def test_complete_target_title_kept(monkeypatch: pytest.MonkeyPatch,
                                    products: dict[str, dict[str, Any]]) -> None:
    # full_name stays the title if no product is registered, or if the registered product
    # accepts full_name as its title or as an alternate title.
    monkeypatch.setattr(target_xml_support, '_registered_xml_dict', _fake_registered(products))

    target = _complete_target({'name': 'Fake', 'full_name': '99999 Fake', 'aliases': [],
                               'mnum': '', 'ttype': TargetType.ASTEROID, 'parent_key': ''})
    assert target['title'] == '99999 Fake'
    assert target['alt_titles'] == []


def test_registered_xml_dict(tmp_path: pathlib.Path,
                             monkeypatch: pytest.MonkeyPatch) -> None:
    # The registered product is read from the committed cache, never from the overlay, and
    # its LID must match exactly.
    _install_existing_product(tmp_path, monkeypatch)
    overlay = tmp_path / 'overlay'
    with target_xml_cache_support.use_local_xml_dir(overlay):
        local = _EXISTING_XML.replace('<title>9999 Testbody', '<title>Revised')
        (overlay / 'asteroid.9999_testbody_1.2_local.xml').write_text(local)
        (overlay / 'asteroid.8888_other_1.0_local.xml').write_text(local)

        registered = target_xml_cache_support._registered_xml_dict('asteroid.9999_testbody')
        assert registered is not None
        assert registered['title'] == '9999 Testbody'
        assert registered['alt_titles'] == ['AliasA', 'AliasB']

        assert target_xml_cache_support._registered_xml_dict('asteroid.9999_test') is None
        assert target_xml_cache_support._registered_xml_dict('asteroid.8888_other') is None

def test_complete_target_73p_fragment_titles() -> None:
    # With the committed cache: fragments B and C are registered with a space before the
    # fragment letter, G is not registered, and Pluto's "Pluto" is an alternate title of its
    # registered product, "(134340) Pluto".
    lookup = comet_lookup()
    for frag in 'BC':
        target = _complete_target(copy.deepcopy(lookup['73P-' + frag]))
        assert target['title'] == '73P/Schwassmann-Wachmann 3 ' + frag
        assert target['alt_titles'][0] == '73P/Schwassmann-Wachmann 3-' + frag
        assert target['lid_tail'] == 'comet.73p_schwassmann-wachmann_3-' + frag.lower()

    target = _complete_target(copy.deepcopy(lookup['73P-G']))
    assert target['title'] == '73P/Schwassmann-Wachmann 3-G'

    assert _complete_target(copy.deepcopy(STANDARD_BODY_DICT['Pluto']))['title'] == 'Pluto'


##########################################################################################
