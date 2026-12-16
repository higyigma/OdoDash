"""Shared helpers for generalized live vehicle telemetry and EV charging ingestion."""

import math
from datetime import datetime

from app import db
from app.models import CHARGER_TYPES, ChargingSession, _distance_in
from app.utils import parse_decimal, utcnow

VALID_DISTANCE_UNITS = {'km', 'mi'}


def _parse_non_negative_float(raw, field_name):
    """Parse a finite float >= 0 or raise ValueError."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f'{field_name} must be a non-negative number')
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{field_name} must be a non-negative number') from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f'{field_name} must be a non-negative number')
    return value


def _parse_battery_level(raw):
    """Parse an integer battery percentage in [0, 100] or raise ValueError."""
    if raw is None or isinstance(raw, bool):
        raise ValueError('battery_level must be an integer between 0 and 100')
    try:
        numeric = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError('battery_level must be an integer between 0 and 100') from exc
    if not math.isfinite(numeric) or numeric != int(numeric):
        raise ValueError('battery_level must be an integer between 0 and 100')
    level = int(numeric)
    if not 0 <= level <= 100:
        raise ValueError('battery_level must be an integer between 0 and 100')
    return level


def _resolve_distance_unit(raw_unit, vehicle, field_name):
    """Validate an explicit distance unit or fall back to the vehicle's unit."""
    if raw_unit is None or raw_unit == '':
        return vehicle.get_effective_odometer_unit()
    unit = str(raw_unit).strip().lower()
    if unit not in VALID_DISTANCE_UNITS:
        raise ValueError(f'{field_name} must be one of: km, mi')
    return unit


def apply_vehicle_telemetry(vehicle, data, *, default_source=None):
    """Validate and store live telemetry fields on ``vehicle``.

    Does not commit the session; caller commits. Returns ``(True, None)`` on
    success or ``(False, error_message)`` on validation failure.
    """
    if not isinstance(data, dict) or not data:
        return False, 'JSON body required'

    telemetry_keys = ('odometer', 'battery_level', 'battery_range', 'charging_state')
    has_payload = any(k in data and data[k] is not None for k in telemetry_keys)
    if not has_payload:
        return False, (
            'At least one telemetry field is required: '
            'odometer, battery_level, battery_range, charging_state'
        )

    first_update = vehicle.telemetry_last_updated is None

    try:
        odo_unit = _resolve_distance_unit(data.get('odometer_unit'), vehicle, 'odometer_unit')
        range_unit = _resolve_distance_unit(
            data.get('range_unit', data.get('odometer_unit')), vehicle, 'range_unit'
        )

        if data.get('odometer') is not None:
            if vehicle.tracks_hours():
                return False, 'Live distance telemetry is not supported for hours-metered vehicles'
            odo_value = _parse_non_negative_float(data['odometer'], 'odometer')
            vehicle.telemetry_odometer = _distance_in(odo_value, odo_unit, 'km')

        if data.get('battery_level') is not None:
            vehicle.telemetry_battery_level = _parse_battery_level(data['battery_level'])

        if data.get('battery_range') is not None:
            range_value = _parse_non_negative_float(data['battery_range'], 'battery_range')
            vehicle.telemetry_battery_range = _distance_in(range_value, range_unit, 'km')

        if 'charging_state' in data:
            raw_state = data['charging_state']
            if raw_state is None or raw_state == '':
                vehicle.telemetry_charging_state = None
            else:
                vehicle.telemetry_charging_state = str(raw_state).strip()[:40]

        if 'source' in data and data['source'] is not None:
            source = str(data['source']).strip()[:50]
            vehicle.telemetry_source = source or default_source
        elif default_source and not vehicle.telemetry_source:
            vehicle.telemetry_source = default_source

        if 'enable_odometer' in data and isinstance(data['enable_odometer'], bool):
            vehicle.telemetry_enabled = data['enable_odometer']
        elif first_update and data.get('odometer') is not None and not vehicle.telemetry_enabled:
            vehicle.telemetry_enabled = True
    except ValueError as exc:
        return False, str(exc)

    vehicle.telemetry_last_updated = utcnow()
    return True, None


def _parse_optional_time(value):
    """Parse HH:MM or HH:MM:SS time strings."""
    if not isinstance(value, str):
        raise ValueError('Invalid time format. Use HH:MM')
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise ValueError('Invalid time format. Use HH:MM')


def create_charging_session_from_payload(vehicle, user, data):
    """Validate, deduplicate, and build a ``ChargingSession`` from API JSON.

    Auto-estimates ``kwh_added`` from ``vehicle.battery_capacity`` and SOC
    delta when ``kwh_added`` is omitted. Returns ``(session, created, error)``.
    """
    if not isinstance(data, dict) or not data:
        return None, False, ('JSON body required', 'invalid_request', 400)

    if not data.get('date'):
        return None, False, ('date is required (YYYY-MM-DD)', 'validation_error', 400)

    try:
        parsed_date = datetime.strptime(data['date'], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None, False, ('Invalid date format. Use YYYY-MM-DD', 'validation_error', 400)

    external_id = None
    if data.get('external_id') is not None and str(data.get('external_id')).strip():
        external_id = str(data['external_id']).strip()[:100]
        existing = ChargingSession.query.filter_by(external_id=external_id).first()
        if existing is not None:
            if existing.vehicle_id != vehicle.id:
                return None, False, ('external_id already belongs to another vehicle', 'conflict', 409)
            return existing, False, None

    if data.get('charger_type'):
        valid_charger_types = [c[0] for c in CHARGER_TYPES]
        if data['charger_type'] not in valid_charger_types:
            return None, False, (
                f'charger_type must be one of: {", ".join(valid_charger_types)}',
                'validation_error',
                400,
            )

    try:
        start_time = _parse_optional_time(data['start_time']) if data.get('start_time') else None
        end_time = _parse_optional_time(data['end_time']) if data.get('end_time') else None
    except ValueError as exc:
        return None, False, (str(exc), 'validation_error', 400)

    try:
        start_soc = int(data['start_soc']) if data.get('start_soc') is not None else None
        end_soc = int(data['end_soc']) if data.get('end_soc') is not None else None
        if (start_soc is not None and not 0 <= start_soc <= 100) or (
            end_soc is not None and not 0 <= end_soc <= 100
        ):
            return None, False, ('State of charge must be between 0 and 100', 'validation_error', 400)

        kwh_added = parse_decimal(data.get('kwh_added'))
        if kwh_added is None:
            kwh_added = ChargingSession.estimate_kwh_added(vehicle, start_soc, end_soc)

        session = ChargingSession(
            vehicle_id=vehicle.id,
            user_id=user.id,
            date=parsed_date,
            start_time=start_time,
            end_time=end_time,
            odometer=parse_decimal(data.get('odometer')),
            kwh_added=kwh_added,
            start_soc=start_soc,
            end_soc=end_soc,
            cost_per_kwh=parse_decimal(data.get('cost_per_kwh')),
            total_cost=parse_decimal(data.get('total_cost')),
            charger_type=data.get('charger_type'),
            location=data.get('location'),
            network=data.get('network'),
            external_id=external_id,
            notes=data.get('notes'),
        )
    except (TypeError, ValueError):
        return None, False, ('Numeric fields must be valid numbers', 'validation_error', 400)

    if session.kwh_added and session.cost_per_kwh and not session.total_cost:
        session.total_cost = round(session.kwh_added * session.cost_per_kwh, 2)

    db.session.add(session)
    db.session.commit()
    return session, True, None
