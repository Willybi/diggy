"""Round-trip test for the Channel model (C14.b / L1).

Self-contained: builds its OWN in-memory SQLite engine and creates only the
channels table, so it does not touch the PG fixtures/conftest harness (xdist
safe). Proves the model is SQLite-buildable (partial index carries sqlite_where,
JSON column) and that the boolean defaults + a minimal row round-trip.
"""
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models.channel import Channel, ChannelLinkProposal


def test_channel_round_trip():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Channel.__table__.create(engine)

    with Session(engine) as session:
        session.add(
            Channel(
                platform="youtube",
                external_id="UC1234567890",
                name="Boiler Room",
                channel_type="organizer",
                watched=True,
                signals={"subs": 1000},
            )
        )
        session.commit()

    with Session(engine) as session:
        row = session.query(Channel).filter_by(external_id="UC1234567890").one()
        assert row.platform == "youtube"
        assert row.name == "Boiler Room"
        assert row.channel_type == "organizer"
        assert row.watched is True
        # server_default="false" applies to an unset boolean
        assert row.excluded is False
        assert row.signals == {"subs": 1000}
        assert row.artist_id is None


def test_channel_minimal_row_defaults():
    """A minimal row (only the NOT NULL cols) gets its boolean server_defaults."""
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Channel.__table__.create(engine)

    with Session(engine) as session:
        session.add(Channel(platform="youtube", name="Some Artist"))
        session.commit()

    with Session(engine) as session:
        row = session.query(Channel).one()
        assert row.external_id is None
        assert row.channel_type is None
        assert row.watched is False
        assert row.excluded is False


# ── ChannelLinkProposal (C14.d / L1) ──────────────────────────────────────────


def _proposal_engine():
    """Own SQLite engine with the proposal table and its FK targets."""
    from models.artist import Artist

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Artist.__table__.create(engine)
    Channel.__table__.create(engine)
    ChannelLinkProposal.__table__.create(engine)
    return engine


def test_channel_link_proposal_round_trip_and_defaults():
    engine = _proposal_engine()

    with Session(engine) as session:
        session.add(
            ChannelLinkProposal(
                subject_kind="organizer",
                subject_key="org:boiler room",
                org_name="Boiler Room",
                proposed_external_id="UCboiler",
                proposed_name="Boiler Room",
                decision="review",
                reason="name_match",
                sources={"wikidata": {"p2397": "UCboiler"}},
            )
        )
        session.commit()

    with Session(engine) as session:
        row = session.query(ChannelLinkProposal).one()
        assert row.subject_kind == "organizer"
        assert row.subject_key == "org:boiler room"
        assert row.artist_id is None
        assert row.current_channel_id is None
        # defaults
        assert row.proposal_kind == "link"
        assert row.platform == "youtube"
        assert row.state == "pending"
        assert row.decided_at is None
        assert row.created_at is not None
        assert row.updated_at is not None
        assert row.sources == {"wikidata": {"p2397": "UCboiler"}}


def test_channel_link_proposal_unique_subject_and_channel():
    import pytest
    from sqlalchemy.exc import IntegrityError

    engine = _proposal_engine()

    def _proposal(subject_key, external_id):
        return ChannelLinkProposal(
            subject_kind="artist",
            subject_key=subject_key,
            proposed_external_id=external_id,
            decision="auto",
        )

    with Session(engine) as session:
        session.add(_proposal("artist:1", "UCa"))
        # Same subject, other channel / other subject, same channel: allowed.
        session.add(_proposal("artist:1", "UCb"))
        session.add(_proposal("artist:2", "UCa"))
        session.commit()

    with Session(engine) as session:
        session.add(_proposal("artist:1", "UCa"))
        with pytest.raises(IntegrityError):
            session.commit()
