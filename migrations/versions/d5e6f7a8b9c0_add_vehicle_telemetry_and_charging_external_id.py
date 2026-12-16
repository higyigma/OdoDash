"""add generalized vehicle telemetry and charging external_id

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b0
Create Date: 2026-12-15 19:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd5e6f7a8b9c0'
down_revision = 'c4d5e6f7a8b0'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    vehicle_cols = {c['name'] for c in inspector.get_columns('vehicles')}
    cols_to_add = [
        ('telemetry_enabled', sa.Column('telemetry_enabled', sa.Boolean(), nullable=True)),
        ('telemetry_source', sa.Column('telemetry_source', sa.String(length=50), nullable=True)),
        ('telemetry_odometer', sa.Column('telemetry_odometer', sa.Float(), nullable=True)),
        ('telemetry_battery_level', sa.Column('telemetry_battery_level', sa.Integer(), nullable=True)),
        ('telemetry_battery_range', sa.Column('telemetry_battery_range', sa.Float(), nullable=True)),
        ('telemetry_charging_state', sa.Column('telemetry_charging_state', sa.String(length=40), nullable=True)),
        ('telemetry_last_updated', sa.Column('telemetry_last_updated', sa.DateTime(), nullable=True)),
    ]
    missing_vehicle_cols = [col for name, col in cols_to_add if name not in vehicle_cols]
    if missing_vehicle_cols:
        with op.batch_alter_table('vehicles', schema=None) as batch_op:
            for col in missing_vehicle_cols:
                batch_op.add_column(col)

    # Backfill generalized telemetry fields from existing Tessie state.
    vehicles = sa.table(
        'vehicles',
        sa.column('tessie_enabled', sa.Boolean),
        sa.column('tessie_last_odometer', sa.Float),
        sa.column('tessie_battery_level', sa.Integer),
        sa.column('tessie_battery_range', sa.Float),
        sa.column('tessie_last_updated', sa.DateTime),
        sa.column('telemetry_enabled', sa.Boolean),
        sa.column('telemetry_source', sa.String),
        sa.column('telemetry_odometer', sa.Float),
        sa.column('telemetry_battery_level', sa.Integer),
        sa.column('telemetry_battery_range', sa.Float),
        sa.column('telemetry_last_updated', sa.DateTime),
    )
    has_tessie = sa.or_(vehicles.c.tessie_enabled.is_(True), vehicles.c.tessie_last_updated.isnot(None))
    bind.execute(
        vehicles.update()
        .where(sa.and_(vehicles.c.telemetry_last_updated.is_(None), has_tessie))
        .values(
            telemetry_enabled=vehicles.c.tessie_enabled,
            telemetry_source='Tessie',
            telemetry_odometer=vehicles.c.tessie_last_odometer,
            telemetry_battery_level=vehicles.c.tessie_battery_level,
            telemetry_battery_range=vehicles.c.tessie_battery_range,
            telemetry_last_updated=vehicles.c.tessie_last_updated,
        )
    )

    charging_cols = {c['name'] for c in inspector.get_columns('charging_sessions')}
    if 'external_id' not in charging_cols:
        with op.batch_alter_table('charging_sessions', schema=None) as batch_op:
            batch_op.add_column(sa.Column('external_id', sa.String(length=100), nullable=True))

    existing_indexes = {idx['name'] for idx in inspector.get_indexes('charging_sessions')}
    if 'ix_charging_sessions_external_id' not in existing_indexes:
        op.create_index('ix_charging_sessions_external_id', 'charging_sessions', ['external_id'], unique=True)


def downgrade():
    op.drop_index('ix_charging_sessions_external_id', table_name='charging_sessions')

    with op.batch_alter_table('charging_sessions', schema=None) as batch_op:
        batch_op.drop_column('external_id')

    with op.batch_alter_table('vehicles', schema=None) as batch_op:
        batch_op.drop_column('telemetry_last_updated')
        batch_op.drop_column('telemetry_charging_state')
        batch_op.drop_column('telemetry_battery_range')
        batch_op.drop_column('telemetry_battery_level')
        batch_op.drop_column('telemetry_odometer')
        batch_op.drop_column('telemetry_source')
        batch_op.drop_column('telemetry_enabled')
