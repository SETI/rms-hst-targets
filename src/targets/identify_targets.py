##########################################################################################
# identify_targets.py
##########################################################################################
"""Identify the target bodies of an HST observation from its SPT/SHF header.

The `identify_target_dicts` function examines the target description keywords of an SPT or
SHF header (TARGNAME, TARDESCR, TARKEY*, and the MT_LV* moving target descriptions) and
returns a list of dictionaries, one for each body relevant to the observation. Bodies
are identified by name whenever possible and are confirmed against the orbital elements
embedded in the MT_LV1_* keywords: comets by direct element comparison, minor planets by
propagating their catalog orbit to the observation time and comparing the sky position
to RA_TARG/DEC_TARG. When no name can be recognized, the body is identified by searching
the comet database or the Minor Planet Center for the nearest orbital elements.

`identify_targets` is the same but returns the path to each body's PDS4 target context
product instead of its dictionary. `lids_from_target_paths` converts those paths to the
PDS4 logical identifiers of the products, which are encoded in their file names.

To use::

    from targets.identify_targets import (identify_target_dicts, identify_targets,
                                          lids_from_target_paths)
    from targets import TargetIdentificationFailure

"""

import math
import pathlib
import re
from datetime import datetime, timedelta
from logging import Logger

from targets._utils                   import (_collect_strings, _headers_by_visit,
                                              _parse_mt_lv, _unique_targets,
                                              NotPlanetaryError,
                                              TargetIdentificationFailure)
from targets._DISALLOWED_MINOR_PLANET_NAMES import _DISALLOWED_MINOR_PLANET_NAMES
from targets._HST_PROGRAM_OVERRIDES   import _HST_PROGRAM_OVERRIDES
from targets.categorize_minor_planet  import categorize_minor_planet
from targets.comet_identifiers        import comet_identifiers
from targets.cometdb                  import query_comet_by_elements
from targets.hst_repairs              import hst_repairs
from targets.identify_standard_body   import identify_standard_body
from targets.minor_planet_identifiers import minor_planet_identifiers
from targets.mpc_tools                import (element_resid, mpc_query_by_elements,
                                              mpc_query_by_name)
from targets.target_xml_cache_support import _BASENAME_SPLITTER
from targets.target_xml_support       import (_complete_target, _LID_PREFIX,
                                              get_target_xml_path)
from targets.targettype               import TargetType

# A TARG_ID that names a target of the program, e.g. "13936_1"
_TARG_ID_REGEX = re.compile(r'\d+_\w+')

_DISALLOWED_UC = {name.upper() for name in _DISALLOWED_MINOR_PLANET_NAMES}
_MINOR_PLANET_TTYPES = set(TargetType.MCODES + TargetType.MINOR_PLANET)

# A minor planet identified by name is confirmed if its propagated sky position falls
# within max(radec_tolerance, _RADEC_TOLERANCE_PER_YEAR * epoch gap) of RA_TARG/DEC_TARG,
# capped at _RADEC_TOLERANCE_MAX. The per-year term allows for the drift between the
# ephemeris HST planned with and the (often much later) catalog orbit; newly discovered
# TNOs commonly show tens of arcsec of drift per year of epoch gap. The whole tolerance
# scales as 1/distance, because a fixed orbit uncertainty subtends a larger angle for a
# body observed close to the Earth (e.g., a near-Earth asteroid during a flyby).
_RADEC_TOLERANCE_PER_YEAR = 30.     # arcsec per year between catalog epoch and obs time
_RADEC_TOLERANCE_MAX = 600.         # arcsec, upper limit before distance scaling

# A minor planet identified by an element search alone (no name) must fall this close to
# RA_TARG/DEC_TARG (scaled as above) and must beat the second-nearest candidate by a
# factor of two to be believed.
_FALLBACK_RADEC_TOLERANCE = 60.     # arcsec
_FALLBACK_CANDIDATES = 25           # element-search candidates to test by sky position

# RA_TARG/DEC_TARG can only confirm or refute a body if it tracks the header's own
# ephemeris (it normally reproduces the MT_LV1 orbit to ~arcsec; see
# targets/programs/reality_check_radec.py). When it is farther than this from the header
# orbit, the pointing is offset from the body and the sky-position tests are skipped.
_SELF_CONSISTENCY_MAX = 60.         # arcsec, before distance scaling

# When a body identified by name fails the sky-position test but its catalog orbit still
# broadly matches the header elements, the mismatch is attributed to an orbit revision
# after the observation (common for single-opposition TNOs) rather than to a wrong
# identification. Larger discrepancies mean the name resolved to the wrong body.
_REVISED_ORBIT_RMS = 1.0

_MONTHS = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN',
           'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC']

##########################################################################################
# Date handling
##########################################################################################


def _hst_time(text: str) -> datetime:
    """Parse an HST "YYYY.DDD:hh:mm:ss" (day-of-year) time into a datetime."""

    left, hh, mm, ss = text.strip().split(':')
    year, doy = left.split('.')
    return (datetime(int(year), 1, 1)
            + timedelta(days=int(doy) - 1, hours=int(hh), minutes=int(mm),
                        seconds=int(ss)))


def _obs_midpoint(header: dict) -> datetime | None:
    """The midpoint of PSTRTIME/PSTPTIME, rounded to the second; None if unavailable."""

    try:
        t0 = _hst_time(str(header['PSTRTIME']))
        t1 = _hst_time(str(header['PSTPTIME']))
    except (KeyError, ValueError):
        return None

    mid = t0 + (t1 - t0) / 2
    return (mid + timedelta(seconds=0.5)).replace(microsecond=0)


def _dt_to_str(dt: datetime) -> str:
    """Format a datetime as "DD-MON-YYYY:hh:mm:ss"."""

    return (f'{dt.day:02d}-{_MONTHS[dt.month - 1]}-{dt.year:04d}:'
            f'{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}')


def _epoch_dt(text: str) -> datetime:
    """Parse a normalized "DD-MON-YYYY:hh:mm:ss" date back into a datetime."""

    datep, _, timep = text.partition(':')
    dd, mon, yy = datep.split('-')
    hh, mm, ss = timep.split(':') if timep else (0, 0, 0)
    return datetime(int(yy), _MONTHS.index(mon.upper()) + 1, int(dd),
                    int(hh), int(mm), int(ss))


def _angsep_arcsec(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle separation between two (RA, Dec) points in degrees, in arcsec."""

    r1, d1, r2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    a = (math.sin((d2 - d1) / 2.)**2
         + math.cos(d1) * math.cos(d2) * math.sin((r2 - r1) / 2.)**2)
    return math.degrees(2. * math.asin(min(1., math.sqrt(a)))) * 3600.


##########################################################################################
# Sky positions
##########################################################################################

def _elements_to_j2000(elements: dict, logger: Logger | None) -> dict:
    """Rotate B1950 orbital elements to J2000 if needed and possible."""

    if elements.get('EQUINOX', 'J2000') not in ('B1950', '1950', 'FK4'):
        return elements

    try:
        from targets.orbital_radec import rotate_elements_to_j2000
    except ImportError:                                     # pragma: no cover
        logger and logger.warning('palpy unavailable; B1950 elements not rotated '
                                  'to J2000')
        return elements

    logger and logger.info('Rotating B1950 orbital elements to J2000')
    return rotate_elements_to_j2000(elements, equinox=elements['EQUINOX'])


def radec_offset(
    body: dict,
    obs_time: datetime,
    ra_targ: float,
    dec_targ: float,
    logger: Logger | None
) -> tuple[float, float] | None:
    """Propagate a set of minor planet orbital elements to the observation time and
    compare the sky position to the header target position.

    Parameters:
        body: A dictionary of orbital elements including "A", "E", "I", "O", "W", "M",
            and "EPOCH": either a minor planet dictionary carrying its catalog elements
            or the parsed MT_LV1 elements of the header itself.
        obs_time: The observation midpoint.
        ra_targ: The header RA_TARG in degrees.
        dec_targ: The header DEC_TARG in degrees.
        logger: An optional Logger for messages.

    Returns:
        A tuple `(offset, gap, delta)` giving the angular offset in arcsec, the time
        between the element epoch and the observation in years, and the geocentric
        distance in AU; None if the position could not be calculated.
    """

    missing = [key for key in ('A', 'E', 'I', 'O', 'W', 'M', 'EPOCH')
               if key not in body]
    if missing:
        logger and logger.info(f'Sky position not computed; elements missing {missing}')
        return None

    try:
        from targets.orbital_radec import asteroid_radec
    except ImportError:
        logger and logger.warning('palpy unavailable; sky position check skipped')
        return None

    obs = _dt_to_str(obs_time)
    try:
        # Propagate with major-planet perturbations so a stale catalog epoch is not
        # itself the source of the offset; fall back to two-body if the perturbation
        # integrator rejects the elements
        try:
            result = asteroid_radec(a=body['A'], e=body['E'], incl=body['I'],
                                    node=body['O'], arg_peri=body['W'],
                                    mean_anom=body['M'], epoch=body['EPOCH'],
                                    time=obs, perturb=True)
        except Exception:
            result = asteroid_radec(a=body['A'], e=body['E'], incl=body['I'],
                                    node=body['O'], arg_peri=body['W'],
                                    mean_anom=body['M'], epoch=body['EPOCH'],
                                    time=obs, perturb=False)
    except Exception as e:
        logger and logger.warning(f'Sky position calculation failed: {e}')
        return None

    offset = _angsep_arcsec(ra_targ, dec_targ, result.ra, result.dec)
    gap = abs((obs_time - _epoch_dt(body['EPOCH'])).days) / 365.25
    return (offset, gap, result.delta)


def _position_tolerance(base: float, gap: float, delta: float) -> float:
    """The tolerance in arcsec on a sky-position offset.

    Parameters:
        base: The base tolerance in arcsec.
        gap: Years between the catalog epoch and the observation.
        delta: The geocentric distance of the body in AU.
    """

    tolerance = min(max(base, _RADEC_TOLERANCE_PER_YEAR * gap), _RADEC_TOLERANCE_MAX)
    return tolerance * max(1., 1. / delta)


def minor_planet_by_radec(
    elements: dict,
    obs_time: datetime | None,
    ra_targ: float | None,
    dec_targ: float | None,
    mp_rms: float,
    logger: Logger | None
) -> tuple[dict, float] | None:
    """Identify a minor planet by searching the MPC for nearby orbital elements and
    selecting the candidate closest to the header target position.

    Parameters:
        elements: The J2000 orbital elements from the header.
        obs_time: The observation midpoint; None if unavailable.
        ra_targ: The header RA_TARG in degrees; None if unavailable.
        dec_targ: The header DEC_TARG in degrees; None if unavailable.
        mp_rms: Upper limit on the fractional RMS element discrepancy for a candidate to
            be considered at all.
        logger: An optional Logger for messages.

    Returns:
        A tuple `(body, rms)` for the winning candidate, or None if no candidate came
        believably close to the target position.
    """

    if obs_time is None or ra_targ is None or dec_targ is None:
        logger and logger.info('Position-based identification unavailable; observation '
                               'time or target position missing')
        return None

    # A position search is meaningless unless RA_TARG tracks the header ephemeris
    self_info = radec_offset(elements, obs_time, ra_targ, dec_targ, logger)
    if self_info is not None:
        self_offset, _, self_delta = self_info
        if self_offset > _position_tolerance(_SELF_CONSISTENCY_MAX, 0., self_delta):
            logger and logger.info(f'RA_TARG/DEC_TARG is {self_offset:.1f}" from the '
                                   'header ephemeris; position-based identification '
                                   'unavailable')
            return None

    try:
        results = mpc_query_by_elements(elements, count=_FALLBACK_CANDIDATES,
                                        logger=logger)
    except Exception as e:
        logger and logger.error(f'MPC element search failed: {e}')
        return None

    candidates = []     # (offset, gap, delta, body, rms)
    for body, rms in results[:5]:
        if rms > mp_rms:
            continue
        info = radec_offset(body, obs_time, ra_targ, dec_targ, logger)
        if info is None:
            continue
        offset, gap, delta = info
        candidates.append((offset, gap, delta, body, rms))
        name = body['full_name']
        logger and logger.info(f'Candidate "{name}": element RMS '
                               f'{rms:.4f}, sky offset {offset:.1f}"')

    if not candidates:
        logger and logger.info('No MPC candidate passed the element and position tests')
        return None

    candidates.sort(key=lambda c: c[0])
    offset, gap, delta, body, rms = candidates[0]

    tol = _position_tolerance(_FALLBACK_RADEC_TOLERANCE, gap, delta)
    if offset > tol:
        name = body['full_name']
        logger and logger.info(f'Nearest candidate "{name}" is {offset:.1f}" '
                               f'from RA_TARG/DEC_TARG, beyond tolerance {tol:.1f}"')
        return None
    if len(candidates) > 1 and offset > candidates[1][0] / 2.:
        logger and logger.info('Position test is ambiguous; the two nearest candidates '
                               f'are {offset:.1f}" and {candidates[1][0]:.1f}" from '
                               'RA_TARG/DEC_TARG')
        return None

    name = body['full_name']
    logger and logger.info(f'"{name}" identified by sky position: {offset:.1f}" from '
                           'RA_TARG/DEC_TARG')
    return (body, rms)


##########################################################################################
# identify_target_dicts() and identify_targets()
##########################################################################################


def _is_mp(ttypes):
    return bool(_MINOR_PLANET_TTYPES & set(ttypes))


def _is_comet(ttypes):
    return TargetType.COMET in ttypes


def _has_orbital_elements(elements):
    """True if a parsed MT_LV1 dictionary carries usable orbital elements (as opposed to
    an "STD =", "FILE =", or empty ephemeris field)."""
    return 'E' in elements and ('A' in elements or 'Q' in elements)


def identify_target_dicts(
    headers: list[dict], *,
    comet_rms: float = 0.1,
    mp_rms: float = 0.08,
    radec_delta: float = 120.,
    logger: Logger | None = None
) -> list[dict]:
    """Identify the target bodies of an HST observation from its SPT/SHF header.

    An observation whose MT_LV1_* keywords track a standard body (a planet or satellite,
    given as an "STD" field) is a standard-body observation; `identify_standard_body`
    resolves it from the header alone, including any additional standard bodies named in
    the target description, and its result is returned directly.

    Otherwise the target is a small body. It is identified by name using the TARGNAME,
    TARDESCR, and TARKEY* keywords and then confirmed against the orbital elements in the
    MT_LV1_* keywords: a comet by comparing Q, E, I, O, and W directly; a minor planet by
    propagating its catalog orbit to the observation midpoint and comparing the sky
    position to RA_TARG/DEC_TARG. When no name can be recognized, a comet is identified by
    searching the comet database for the nearest orbital elements, and a minor planet by
    retrieving Minor Planet Center bodies with nearby elements and selecting the one
    closest to RA_TARG/DEC_TARG.

    Parameters:
        header: The SPT/SHF header, either an astropy.io.fits.Header or a plain
            dictionary of keyword values. The keywords used are TARG_ID, TARGNAME,
            TARDESCR/TARDESC*, TARKEY1-9, MT_LV1_*, MT_LV2_*, RA_TARG, DEC_TARG,
            PSTRTIME, and PSTPTIME, plus PROPOSID when TARG_ID is empty.
        comet_rms: Upper limit on the fractional root-mean-square discrepancy between
            the header orbital elements and those of an identified comet.
        mp_rms: Upper limit on the fractional root-mean-square discrepancy between the
            header orbital elements and those of an identified minor planet.
        radec_delta: Base tolerance in arcsec on the offset between the propagated
            sky position of an identified minor planet and RA_TARG/DEC_TARG. The
            tolerance is scaled up when the catalog epoch is far from the observation
            and when the body is much closer to the Earth than 1 AU.
        logger: An optional Logger; the full narrative of how each target was identified
            is reported at INFO level, and failures at ERROR level.

    Returns:
        A list of body dictionaries, one per relevant target, with the body observed in
        the field of view first and the body HST tracked (if distinct) last. Every
        dictionary contains at least "name", "full_name", "ttype", "ttype_name",
        "naif_id" (or None), "aliases", "parent_key", and "lid_suffix"; small bodies
        also carry their orbital elements. Blind TNO surveys yield a single placeholder
        body named "Survey HST-nnnnn", and TNOs that never received an MPC designation
        one named "Unknown HST-nnnnn", where nnnnn is the five-digit HST program ID.
        The returned list always contains at least one body; when no target can be
        identified, TargetIdentificationFailure is raised rather than an empty list
        returned.

    Raises:
        NotPlanetaryError: If the visit is not a planetary observation at all, such as an
            instrument calibration exposure pointed at a star. A visit qualifies if any
            header tracks a moving target, declares TARGCAT "SOLAR SYSTEM", or was taken
            with FGS or HSP, whose targets are the occulted stars rather than the body.
            An entry in `_HST_PROGRAM_OVERRIDES` overrides the test either way.
        TargetIdentificationFailure: If no target can be identified (including programs
            with no identifiable target, such as anti-solar pointings and slew tests), or
            if a target identified by name is incompatible with the orbital elements or
            target position in the header. `NotPlanetaryError` is a subclass, so catching
            this catches both.
    """

    header_lists = _headers_by_visit(headers)
    if len(header_lists) > 1:
        raise ValueError('Multiple visits among headers provided')

    unique_headers = _unique_targets(headers)

    # Apply repairs
    repaired_headers = []
    unrepaired_headers = []
    for header in unique_headers:
        targ_id = str(header.get('TARG_ID', ''))
        keys = [targ_id, targ_id.partition('_')[0] + '_*']
        # An exposure with no TARG_ID of the form "<program>_<n>", such as an internal FOS
        # exposure (none) or an ACS parallel field ("ANY"), is keyed by program and
        # TARGNAME instead, e.g. "2569:TALED"
        if not _TARG_ID_REGEX.fullmatch(targ_id.strip()):
            program = str(header.get('PROPOSID', '')).strip()
            targname = str(header.get('TARGNAME', '')).strip().upper()
            if program and targname:
                keys = [f'{program}:{targname}']
        repair = None
        for key in keys:
            if key in _HST_PROGRAM_OVERRIDES:
                repair = _HST_PROGRAM_OVERRIDES[key]
                filename = header['FILENAME'].upper()
                logger and logger.info(f'Override applied to {filename}')
                subdict = {k: v for k, v in repair.items() if k.isupper()}
                if subdict:
                    logger and logger.info(f'Header replacements: {subdict}')
                if 'dict' in repair:
                    logger and logger.info(f'Target added: {repair["dict"]["full_name"]}')
                if 'addition' in repair:
                    logger and logger.info(f'Target added: {repair["addition"]}')
                header = dict(header)
                header.update(repair)

        if repair is None:
            unrepaired_headers.append(header)
        else:
            repaired_headers.append(header)

    # Reject a visit that is not a planetary observation at all, such as an instrument
    # calibration program pointed at a star. The test is per visit rather than per header:
    # an acquisition or companion exposure is routinely recorded as a POINT TARGET beside
    # the moving-target science exposure, so one such header does not make the visit
    # non-planetary. A visit qualifies if any header tracks a moving target, declares
    # TARGCAT "SOLAR SYSTEM", or was taken with FGS or HSP, the instruments used to time
    # stellar occultations, whose targets are the occulted stars rather than the body.
    # TARGCAT is what separates a slow body archived as a fixed target -- Quaoar in visit
    # J8I702 is a POINT TARGET, being far too distant to need tracking -- from a genuine
    # calibration exposure, which says CALIBRATION, STAR, GALAXY or UNIDENTIFIED instead.
    #
    # Headers carrying an override are exempt, which is how _HST_PROGRAM_OVERRIDES
    # circumvents this. Headers with no TAR_TYPE cannot be judged and so neither reject nor
    # rescue; the synthetic headers built for an 'addition' below, which carry only
    # FILENAME and TARGNAME (or MT_LV1_1), are the usual case and must not trip this on the
    # recursive call.
    judgeable = [h for h in unique_headers if 'TAR_TYPE' in h]
    if judgeable and not repaired_headers:
        if not any(h['TAR_TYPE'] == 'MOVING TARGET'
                   or str(h.get('TARGCAT', '')).upper().startswith('SOLAR SYSTEM')
                   or h['FILENAME'][:1].upper() in ('F', 'V') for h in judgeable):
            visit = judgeable[0]['FILENAME'][:6].upper()
            files = ', '.join(sorted(h['FILENAME'].upper() for h in judgeable))
            message = (f'Visit {visit} does not describe a moving target or a stellar '
                       f'occultation: {files}')
            logger and logger.error(message)
            raise NotPlanetaryError(message)

    # Check for special overrides
    extra_dicts = []
    extra_headers = []
    done = False
    for header in repaired_headers:
        if 'reject' in header:
            message = (f'File {header["FILENAME"].upper()} does not describe a planetary '
                       'observation')
            logger and logger.error(message)
            raise NotPlanetaryError(message)

        if 'dict' in header:
            if header['dict'] not in extra_dicts:
                extra_dicts.append(header['dict'])
            del header['dict']

        if 'addition' in header:
            # "STD=<body>" adds a standard body, such as a planet, which is identified
            # from MT_LV1_1 rather than by name
            addition = header['addition']
            field = 'MT_LV1_1' if addition.upper().startswith('STD=') else 'TARGNAME'
            extra_headers.append({'FILENAME': header['FILENAME'], field: addition})
            del header['addition']

        done = done or header.get('done', False)

    # Identify an added body from its synthetic header via a recursive call
    if extra_headers:
        extra_dicts += identify_target_dicts(extra_headers, comet_rms=comet_rms,
                                             mp_rms=mp_rms, radec_delta=radec_delta,
                                             logger=logger)

    if done:
        return extra_dicts

    headers = repaired_headers + unrepaired_headers

    # A standard body observation is identified entirely from the header
    bodies, _unused_words = identify_standard_body(headers, logger=logger)
    if bodies:
        return bodies + extra_dicts

    # Handle each unique header
    cdict_lookup = {}       # name -> (body dict, mt_lv1 elements, unambiguous name?)
    mdict_lookup = {}
    unique_elements = []
    ttype_lookup = {}       # filename -> ttype string
    for header in headers:
        filename = header['FILENAME'].upper()
        logger and logger.info(f'Identifying {filename}...')

        strings = _collect_strings(header, std=True)
        strings, ttypes = hst_repairs(strings, logger=logger)
        ttype_lookup[header['FILENAME']] = ttypes

        # Decide on comet and minor planet tests
        ctest = _is_comet(ttypes)
        mtest = _is_mp(ttypes)
        if not ctest and not mtest:
            ctest = True
            mtest = True

        # Test for comet if selected
        cdicts = []
        csingle = False
        cstrong = set()
        if ctest:
            cdicts, _, _, csingle, cstrong = comet_identifiers(strings, logger=logger)

        # Test for minor planet if selected
        mdicts = []
        single = False
        if mtest:
            mdicts, _, _, single = minor_planet_identifiers(strings, logger=logger)

        # On no minor planet results, test comets anyway
        if mtest and not mdicts and not ctest:
            cdicts, _, _, csingle, cstrong = comet_identifiers(strings, logger=logger)

        # On no comet results, test minor planets anyway
        if ctest and not cdicts and not mtest:
            mdicts, _, _, single = minor_planet_identifiers(strings, logger=logger)

        # Merge "hybrid" bodies (comet and minor planet) into the minor planet
        removals = []
        for k, comet in enumerate(cdicts):
            if (comet_mnum := comet.get('mnum')):
                mdict = mpc_query_by_name(comet_mnum)   # comet info always merged
                found = False
                for test in mdicts:
                    if test.get('mnum') == comet_mnum:
                        found = True
                        break
                if not found:
                    mdicts.append(mdict)
                removals.append(k)
        for k in removals[::-1]:
            cdicts.pop(k)

        # Save every identified body along with elements for further validation
        elements = _parse_mt_lv(header, 'MT_LV1', logger=logger)
        for cdict in cdicts:
            full_name = cdict['full_name']
            strong = cdict['key'] in cstrong
            if full_name in cdict_lookup:
                _, _, prev_single, prev_strong = cdict_lookup[full_name]
                cdict_lookup[full_name] = (cdict, elements, csingle or prev_single,
                                           strong or prev_strong)
            else:
                cdict_lookup[full_name] = (cdict, elements, csingle, strong)
        for mdict in mdicts:
            categorize_minor_planet(mdict, ttypes, logger=logger)
            full_name = mdict['full_name']
            prev_single = (mdict_lookup[full_name][2] if full_name in mdict_lookup
                           else False)
            mdict_lookup[full_name] = (mdict, elements, single or prev_single)

        if _has_orbital_elements(elements) and elements not in unique_elements:
            unique_elements.append(elements)

    # Validate by elements and/or RA/dec
    obs_time = _obs_midpoint(header)
    ra_targ = header.get('RA_TARG')
    dec_targ = header.get('DEC_TARG')
    radec_testable = obs_time is not None and ra_targ is not None and dec_targ is not None

    results = []
    for key, (cdict, elements, single, strong) in cdict_lookup.items():
        rms, count = element_resid(elements, cdict)
        if count == 0:
            # No orbital elements in the header to test against (e.g. a FILE ephemeris).
            # Trust the name match only if it was unambiguous; an ambiguous name such as
            # a bare "Shoemaker-Levy" matches many comets and cannot be confirmed without
            # corroborating elements.
            if single:
                logger and logger.info(f'Comet "{key}" confirmed by name; '
                                       'no orbital elements to test')
                results.append(cdict)
                unique_elements = [e for e in unique_elements if e != elements]
            else:
                logger and logger.info(f'Comet "{key}" rejected; ambiguous name and '
                                       'no orbital elements to test')
        elif rms <= comet_rms:
            logger and logger.info(f'Comet "{key}" elements confirmed; '
                                   f'RMS {rms:.3f} <= {comet_rms}')
            results.append(cdict)
            unique_elements = [e for e in unique_elements if e != elements]
        elif strong:
            # A formal designation names this comet, but the header orbit matches it
            # poorly. The ephemeris is unreliable -- e.g. visit U31501 pairs comet
            # Shoemaker's perihelion distance and time with comet Cernis's orbital angles.
            # Trust the designation and take these elements out of play, so the element
            # search below cannot substitute the comet the corrupted orbit resembles.
            logger and logger.warning(f'Comet "{key}" is unambiguous but element '
                                      f'test failed; RMS {rms:.3f} > {comet_rms})')
            results.append(cdict)
            unique_elements = [e for e in unique_elements if e != elements]
        else:
            logger and logger.debug(f'Comet "{key}" rejected; '
                                    f'element RMS {rms:.3f} > {comet_rms}')

    deferred_singles = []       # (key, mdict, elements, mismatch) awaiting a last-resort
    for key, (mdict, elements, single) in mdict_lookup.items():
        rms, _ = element_resid(elements, mdict)

        # The element test is quick and easy and does not produce false positives
        if rms <= mp_rms:
            logger and logger.info(f'"{key}" elements confirmed; '
                                   f'RMS {rms:.3f} <= {mp_rms}')
            results.append(mdict)
            unique_elements = [e for e in unique_elements if e != elements]
            continue

        # Otherwise, try the sky-position test
        offset = None
        if radec_testable:
            info = radec_offset(mdict, obs_time, ra_targ, dec_targ, logger=logger)
            offset = info[0] if info is not None else None
            if offset is not None and offset <= radec_delta:
                logger and logger.info(f'"{key}" RA/dec confirmed; offset '
                                       f'{offset:.1f}" <= {radec_delta}"')
                results.append(mdict)
                unique_elements = [e for e in unique_elements if e != elements]
                continue

        # Both the element and sky-position tests failed. If the name unambiguously
        # identifies this body, hold it as a last resort (resolved below, only if nothing
        # else can account for the header orbit); otherwise the name match is not
        # trustworthy, so reject it now.
        if single:
            mismatch = (f'RA/dec offset {offset:.1f}"' if offset is not None
                        else f'element RMS {rms:0.3}')
            deferred_singles.append((key, mdict, elements, mismatch))
        elif offset is not None:
            logger and logger.info(f'Minor planet "{key}" rejected; RA/dec offset '
                                   f'{offset:.1f} > {radec_delta} arcsec')
        else:
            logger and logger.info(f'Minor planet "{key}" rejected; '
                                   f'element RMS {rms:.03} > {mp_rms}; '
                                   'RA/dec testing unavailable')

    # Try a global search for any remaining elements
    indices = []
    for k, elements in enumerate(unique_elements):
        result = query_comet_by_elements(elements, logger=logger)
        if result and result[1] <= comet_rms:
            cdict, rms = result
            name = cdict['full_name']
            logger and logger.info(f'Comet "{name}" confirmed by elements; '
                                   f'{rms:.3f} <= {comet_rms}')
            results.append(cdict)
            indices.append(k)
    for k in indices[::-1]:
        unique_elements.pop(k)

    indices = []
    for k, elements in enumerate(unique_elements):
        result = minor_planet_by_radec(elements, obs_time, ra_targ, dec_targ,
                                       mp_rms, logger=logger)
        if result is not None:
            mdict, _ = result
            categorize_minor_planet(mdict, ttypes, logger=logger)
            name = mdict['full_name']
            logger and logger.info(f'Minor planet "{name}" confirmed by RA/dec')
            results.append(mdict)
            indices.append(k)
    for k in indices[::-1]:
        unique_elements.pop(k)

    # Last resort: rescue an unambiguously-named body whose header orbit nothing else
    # could account for. If the header elements were claimed above (by a comet or another
    # minor planet), the off-elements name match is a coincidence (e.g. an asteroid that
    # shares its discoverer's name with the comet actually observed) and stays rejected.
    for key, mdict, elements, mismatch in deferred_singles:
        if elements in unique_elements:
            logger and logger.warning(f'"{key}" name is unambiguous, but orbital '
                                      f'elements do not match the catalog ({mismatch})')
            results.append(mdict)
            unique_elements = [e for e in unique_elements if e != elements]

    # Report any unidentified targets
    for elements in unique_elements:
        # Reverse lookup the header from which these elements were obtained
        for header in headers:
            test_elements = _parse_mt_lv(header, 'MT_LV1')
            if test_elements == elements:
                filename = header["FILENAME"].upper()
                message = (f'Target could not be identified for {filename};'
                           f' TARGNAME={header.get("TARGNAME")}')
                logger and logger.error(message)
                raise TargetIdentificationFailure(message)

    # An empty result means no target could be identified; that is a failure, never a
    # valid return value.
    if not results:
        header = headers[0]
        filename = header["FILENAME"].upper()
        message = (f'Target could not be identified for {filename}; '
                   f'TARGNAME={header.get("TARGNAME")}')
        logger and logger.error(message)
        raise TargetIdentificationFailure(message)

    return results + extra_dicts


def identify_targets(
    headers: list[dict], *,
    comet_rms: float = 0.1,
    mp_rms: float = 0.08,
    radec_delta: float = 120.,
    logger: Logger | None = None
) -> list[pathlib.Path]:
    """Identify the target bodies of an HST observation and return their context products.

    Each identified body dictionary is resolved to the path of its PDS4 target context
    product rather than returned directly. The dictionary is first completed with its PDS
    fields (`_complete_target`), then `get_target_xml_path` returns the path of the
    matching context product, generating a new "_local" product when none exists.

    Unlike `identify_target_dicts`, which handles exactly one visit and rejects headers
    spanning more than one, this function accepts headers from any number of visits. They
    are grouped by the visit encoded in the first six characters of "FILENAME" and each
    visit is identified independently.

    Parameters:
        headers: The SPT/SHF headers, which may span several visits; see
            `identify_target_dicts` for the keywords used.
        comet_rms: Upper limit on the comet element root-mean-square discrepancy.
        mp_rms: Upper limit on the minor-planet element root-mean-square discrepancy.
        radec_delta: Base tolerance in arcsec on the minor-planet sky-position offset.
        logger: An optional Logger.

    Returns:
        A list of `pathlib.Path` objects, one per identified target, ordered by visit and
        then as `identify_target_dicts` returns them. A target common to several visits
        appears once per visit, so callers wanting a unique set must deduplicate.

    Raises:
        NotPlanetaryError: If any one visit is not a planetary observation (see
            `identify_target_dicts`); the remaining visits are abandoned.
        TargetIdentificationFailure: If no target can be identified for any one visit (see
            `identify_target_dicts`); identification of the remaining visits is abandoned.
            Callers that process many visits should catch this per visit, as
            `targets.programs.identify_visit` does, so that one bad visit does not end the
            run.
    """

    paths: list[pathlib.Path] = []
    for header_list in _headers_by_visit(headers):
        visit = header_list[0]['FILENAME'][:6].upper()
        unique_headers = _unique_targets(header_list)
        plural = 's' if len(unique_headers) > 1 else ''
        if len(unique_headers) == len(header_list):
            logger and logger.open(f'Identifying targets for visit {visit} '
                                   f'({len(header_list)} header{plural})', force=True)
        else:
            logger and logger.open(f'Identifying targets for visit {visit} '
                                   f'({len(unique_headers)} unique header{plural})',
                                   force=True)

        try:
            targets = identify_target_dicts(header_list, comet_rms=comet_rms,
                                            mp_rms=mp_rms, radec_delta=radec_delta,
                                            logger=logger)
            paths += [get_target_xml_path(_complete_target(target), logger=logger)
                      for target in targets]
        finally:
            logger and logger.close(force='warning')

    return paths


def lids_from_target_paths(paths: list[pathlib.Path]) -> list[str]:
    """The PDS4 logical identifiers of the given target context products.

    The LID of a target context product is encoded in its file name, which is always
    "<lid_tail>_<version>.xml" or "<lid_tail>_<version>_local.xml", so the LID is
    "urn:nasa:pds:context:target:" followed by the name with its version and any "_local"
    suffix removed. Nothing is read from disk and the files need not exist.

    Parameters:
        paths: The context-product paths, as returned by `identify_targets`.

    Returns:
        The LID of each path, in the order given. There is one LID per path, so a target
        appearing once per visit yields one LID per visit, exactly as `identify_targets`
        returns it.

    Raises:
        ValueError: If a file name is not that of a target context product.
    """

    lids = []
    for path in paths:
        match = _BASENAME_SPLITTER.match(path.name)
        if not match:
            raise ValueError(f'Not a target context product file name: "{path.name}"')
        lids.append(_LID_PREFIX + match.group(1))

    return lids


__all__ = ['identify_target_dicts', 'identify_targets', 'lids_from_target_paths']

##########################################################################################
