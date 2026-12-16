"""Tests for generalized live vehicle telemetry and EV charging estimation."""
from datetime import date
import pytest

from app import db
from app.models import ChargingSession, Vehicle


@pytest.fixture
def ev_vehicle(app, test_user):
    vehicle = Vehicle(
        owner_id=test_user.id,
        name='Solterra EV',
        vehicle_type='car',
        make='Subaru',
        model='Solterra',
        year=2026,
        fuel_type='electric',
        odometer_unit='mi',
        battery_capacity=72.8,
        starting_odometer=1000.0,
    )
    db.session.add(vehicle)
    db.session.commit()
    return vehicle


@pytest.fixture
def ha_headers(test_user):
    token = test_user.generate_ha_token()
    db.session.commit()
    return {'Authorization': f'Bearer {token}'}


class TestTelemetryApiV1:
    def test_requires_api_key(self, client, ev_vehicle):
        resp = client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={'odometer': 1250},
        )
        assert resp.status_code == 401

    def test_push_telemetry_converts_units_and_updates_odometer(
        self, client, api_headers, ev_vehicle
    ):
        resp = client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={
                'odometer': 1500,
                'odometer_unit': 'mi',
                'battery_level': 82,
                'battery_range': 195,
                'charging_state': 'unplugged',
                'source': 'Subaru Connect',
            },
            headers=api_headers,
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['success'] is True
        t = data['telemetry']
        assert t['enabled'] is True
        assert t['source'] == 'Subaru Connect'
        assert t['odometer'] == 1500
        assert t['battery_level'] == 82
        assert abs(t['battery_range'] - 195.0) < 0.2
        assert t['charging_state'] == 'unplugged'

        db.session.refresh(ev_vehicle)
        assert ev_vehicle.get_last_odometer('mi') == 1500
        assert ev_vehicle.get_total_distance('mi') == pytest.approx(500, abs=0.01)

    def test_manual_higher_odometer_is_not_overwritten_by_older_telemetry(
        self, client, api_headers, test_user, ev_vehicle
    ):
        client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={'odometer': 1200},
            headers=api_headers,
        )
        db.session.add(
            ChargingSession(
                vehicle_id=ev_vehicle.id,
                user_id=test_user.id,
                date=date(2026, 12, 15),
                odometer=1250.0,
                kwh_added=20.0,
            )
        )
        db.session.commit()
        assert ev_vehicle.get_last_odometer('mi') == 1250

    def test_manual_disable_is_preserved_across_subsequent_pushes(
        self, client, api_headers, ev_vehicle
    ):
        client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={'odometer': 1200},
            headers=api_headers,
        )
        ev_vehicle.telemetry_enabled = False
        db.session.commit()

        resp = client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={'odometer': 1300, 'battery_level': 75},
            headers=api_headers,
        )
        assert resp.status_code == 200
        db.session.refresh(ev_vehicle)
        assert ev_vehicle.telemetry_enabled is False
        assert ev_vehicle.get_last_odometer('mi') == 0

    def test_validation_rejects_invalid_values_and_hours_vehicles(
        self, client, api_headers, test_user, ev_vehicle
    ):
        resp = client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={'battery_level': 120},
            headers=api_headers,
        )
        assert resp.status_code == 400

        resp = client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={'odometer': -5},
            headers=api_headers,
        )
        assert resp.status_code == 400

        tractor = Vehicle(
            owner_id=test_user.id,
            name='Tractor',
            vehicle_type='car',
            tracking_unit='hours',
        )
        db.session.add(tractor)
        db.session.commit()
        resp = client.post(
            f'/api/v1/vehicles/{tractor.id}/telemetry',
            json={'odometer': 50},
            headers=api_headers,
        )
        assert resp.status_code == 400

    def test_other_user_gets_404(self, client, api_headers, admin_user):
        other = Vehicle(
            owner_id=admin_user.id,
            name='Admin EV',
            vehicle_type='car',
            fuel_type='electric',
        )
        db.session.add(other)
        db.session.commit()
        resp = client.post(
            f'/api/v1/vehicles/{other.id}/telemetry',
            json={'odometer': 100},
            headers=api_headers,
        )
        assert resp.status_code == 404


class TestHomeAssistantTelemetryAndCharging:
    def test_ha_telemetry_push_and_overview(self, client, ha_headers, ev_vehicle):
        resp = client.post(
            f'/api/ha/vehicles/{ev_vehicle.id}/telemetry',
            json={
                'odometer': 1600,
                'battery_level': 64,
                'battery_range': 152,
                'charging_state': 'charging',
                'source': 'Subaru Connect',
            },
            headers=ha_headers,
        )
        assert resp.status_code == 200
        overview = client.get('/api/ha/overview', headers=ha_headers).get_json()
        v = next(item for item in overview['vehicles'] if item['id'] == ev_vehicle.id)
        assert v['current_odometer'] == 1600
        assert v['telemetry']['battery_level'] == 64
        assert v['telemetry']['charging_state'] == 'charging'
        assert v['telemetry']['source'] == 'Subaru Connect'

    def test_viewer_role_cannot_push_telemetry_or_charging(
        self, client, test_user, ev_vehicle
    ):
        test_user.role = 'viewer'
        token = test_user.generate_ha_token()
        db.session.commit()
        headers = {'Authorization': f'Bearer {token}'}

        assert client.post(
            f'/api/ha/vehicles/{ev_vehicle.id}/telemetry',
            json={'odometer': 1600},
            headers=headers,
        ).status_code == 403
        assert client.post(
            '/api/ha/charging/add',
            json={'vehicle_id': ev_vehicle.id, 'start_soc': 20, 'end_soc': 80},
            headers=headers,
        ).status_code == 403

    def test_charging_auto_estimates_kwh_and_deduplicates_external_id(
        self, client, ha_headers, ev_vehicle
    ):
        payload = {
            'vehicle_id': ev_vehicle.id,
            'date': '2026-12-15',
            'odometer': 1620,
            'start_soc': 30,
            'end_soc': 80,
            'charger_type': 'level2',
            'external_id': 'subaru-charge-20261215-01',
        }
        resp1 = client.post('/api/ha/charging/add', json=payload, headers=ha_headers)
        assert resp1.status_code == 201
        data1 = resp1.get_json()
        assert data1['created'] is True
        # 72.8 kWh * (80 - 30)% = 36.4 kWh
        assert data1['session']['kwh_added'] == 36.4
        assert data1['session']['external_id'] == 'subaru-charge-20261215-01'

        # Re-sending the same external_id returns the existing session without duplicating.
        resp2 = client.post('/api/ha/charging/add', json=payload, headers=ha_headers)
        assert resp2.status_code == 200
        data2 = resp2.get_json()
        assert data2['created'] is False
        assert data2['id'] == data1['id']
        assert ChargingSession.query.filter_by(vehicle_id=ev_vehicle.id).count() == 1

    def test_v1_charging_respects_explicit_kwh_over_estimate(
        self, client, api_headers, ev_vehicle
    ):
        resp = client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/charging',
            json={
                'date': '2026-12-15',
                'start_soc': 20,
                'end_soc': 80,
                'kwh_added': 41.2,
                'cost_per_kwh': 0.15,
            },
            headers=api_headers,
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data['kwh_added'] == 41.2
        assert data['total_cost'] == 6.18


class TestTelemetryUI:
    def test_vehicle_edit_saves_battery_capacity_and_telemetry_settings(
        self, auth_client, ev_vehicle
    ):
        resp = auth_client.post(
            f'/vehicles/{ev_vehicle.id}/edit',
            data={
                'name': ev_vehicle.name,
                'vehicle_type': ev_vehicle.vehicle_type,
                'tracking_unit': 'mileage',
                'fuel_type': 'electric',
                'battery_capacity': '72.8',
                'telemetry_source': 'Subaru Connect',
                'telemetry_enabled': 'on',
                'is_active': 'on',
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        db.session.refresh(ev_vehicle)
        assert ev_vehicle.battery_capacity == 72.8
        assert ev_vehicle.telemetry_enabled is True
        assert ev_vehicle.telemetry_source == 'Subaru Connect'
        assert b'id="telemetry-section"' in resp.data
        assert b'Subaru Connect' in resp.data

    def test_vehicle_view_shows_live_telemetry_card_and_charging_prefill(
        self, client, auth_client, api_headers, ev_vehicle
    ):
        client.post(
            f'/api/v1/vehicles/{ev_vehicle.id}/telemetry',
            json={
                'odometer': 1750,
                'battery_level': 78,
                'battery_range': 185,
                'charging_state': 'plugged_in',
                'source': 'Subaru Connect',
            },
            headers=api_headers,
        )
        view_page = auth_client.get(f'/vehicles/{ev_vehicle.id}').get_data(as_text=True)
        assert 'id="telemetry-section"' in view_page
        assert '1750' in view_page
        assert '78' in view_page
        assert 'Plugged In' in view_page

        charging_page = auth_client.get('/charging/new').get_data(as_text=True)
        assert 'data-uses-telemetry="true"' in charging_page
        assert 'data-telemetry-odometer="1750"' in charging_page
