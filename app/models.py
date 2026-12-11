
from app import db
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime


class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256))
    role = db.Column(db.String(20), default='agent')  # admin, agent
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)  # linked agent record
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method='pbkdf2:sha256')

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self):
        return self.role == 'admin'

    def __repr__(self):
        return f'<User {self.username}>'


class ScorecardAccess(db.Model):
    """One successful agent self-view of their Jet Center scorecard."""
    __tablename__ = 'scorecard_accesses'
    __table_args__ = (
        db.Index('ix_scorecard_accesses_agent_accessed', 'agent_id', 'accessed_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    accessed_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    agent = db.relationship('Agent', foreign_keys=[agent_id])
    user = db.relationship('User', foreign_keys=[user_id])


class ISAScorecardSnapshot(db.Model):
    """Validated weekly ISA view, independent of agent production attribution."""
    __tablename__ = 'isa_scorecard_snapshots'
    __table_args__ = (db.UniqueConstraint('week_start', name='uq_isa_scorecard_week'),)

    id = db.Column(db.Integer, primary_key=True)
    week_start = db.Column(db.String(10), nullable=False, index=True)
    collected_at = db.Column(db.String(35), nullable=False)
    payload_json = db.Column(db.Text, nullable=False)


class Agent(db.Model):
    __tablename__ = 'agents'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(50))  # Lead Agent, Both L/B
    agent_type = db.Column(db.String(20))  # Team, Individual
    status = db.Column(db.String(20), default='Active')  # Active, Inactive
    split_pct = db.Column(db.Float, default=0.0)
    cap_amount = db.Column(db.Float, default=0.0)
    start_month = db.Column(db.Integer)
    email = db.Column(db.String(120))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    transactions = db.relationship('Transaction', foreign_keys='Transaction.agent_id', backref='agent', lazy='dynamic')
    lead_gen_logs = db.relationship('LeadGenLog', backref='agent', lazy='dynamic')
    business_plans = db.relationship('BusinessPlan', backref='agent', lazy='dynamic')

    def __repr__(self):
        return f'<Agent {self.name}>'


class Transaction(db.Model):
    __tablename__ = 'transactions'
    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)  # nullable for import
    transaction_type = db.Column(db.String(50))   # Listing, Buyer, Other, Referral, Lease, CRE Listing, CRE Buyer, CRE Landlord Rep, CRE Tenant Rep, CRE Business Only
    status = db.Column(db.String(30))             # Active, Pending, Closed, etc.
    sub_status = db.Column(db.String(50))
    lead_type = db.Column(db.String(30))          # Team, Agent
    lead_source = db.Column(db.String(100))       # SOI, Zillow, Veterans United, etc.

    # Naive UTC, matching all other persisted timestamps in this app.
    tdg_certified = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    tdg_certified_at = db.Column(db.DateTime)
    tdg_certified_by = db.Column(db.String(120))

    @property
    def is_certifiable_listing(self):
        return self.transaction_type in ('Listing', 'CRE Listing')

    # Property
    address = db.Column(db.String(300))
    client_name = db.Column(db.String(200))
    location = db.Column(db.String(100))          # Rochester, etc.

    # Dates
    signed_date = db.Column(db.Date)
    mls_live_date = db.Column(db.Date)
    expiry_date = db.Column(db.Date)
    under_contract_date = db.Column(db.Date)
    projected_close_date = db.Column(db.Date)
    close_date = db.Column(db.Date)

    # Financials
    list_price = db.Column(db.Float)
    adj_list_price = db.Column(db.Float)     # adjusted/reduced list price
    sale_price = db.Column(db.Float)
    commission_pct = db.Column(db.Float)
    gci = db.Column(db.Float, default=0.0)
    bonus = db.Column(db.Float)
    transaction_fee = db.Column(db.Float)
    broker_split = db.Column(db.Float)
    franchise_split = db.Column(db.Float)
    referral_fee = db.Column(db.Float)
    referral_pct = db.Column(db.Float)  # stored as decimal e.g. 0.25 for 25%
    net_income = db.Column(db.Float)
    taxes = db.Column(db.Float)
    net_after_taxes = db.Column(db.Float)

    # Agent splits
    primary_agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)
    primary_agent_name = db.Column(db.String(100))
    primary_agent_pct = db.Column(db.Float)
    primary_agent_gci = db.Column(db.Float)
    secondary_agent_name = db.Column(db.String(100))
    secondary_agent_pct = db.Column(db.Float)
    secondary_agent_gci = db.Column(db.Float)
    # Team members 3 & 4
    member3_name = db.Column(db.String(100))
    member3_pct = db.Column(db.Float)
    member3_gci = db.Column(db.Float)
    member4_name = db.Column(db.String(100))
    member4_pct = db.Column(db.Float)
    member4_gci = db.Column(db.Float)

    # Additional financials (CTE parity)
    units = db.Column(db.Float)             # number of units in the deal
    eo_fee = db.Column(db.Float)            # E&O fee
    donation = db.Column(db.Float)          # donation deduction
    other_fee = db.Column(db.Float)         # miscellaneous fee
    old_list_price = db.Column(db.Float)    # price before reduction

    # Extra dates (CTE parity)
    list_date = db.Column(db.Date)          # when listing originally went live

    # Status/flags
    paid = db.Column(db.Boolean, default=False)  # Paid?
    link_to_file = db.Column(db.String(500))     # ∞ link to file

    # Vendors
    mortgage_company = db.Column(db.String(100))
    title_company = db.Column(db.String(100))
    admin_name = db.Column(db.String(100))
    inspection_date = db.Column(db.Date)
    appraisal_date = db.Column(db.Date)

    # Meta
    year = db.Column(db.Integer)
    month = db.Column(db.Integer)
    notes = db.Column(db.Text)
    amt_paid = db.Column(db.Float)     # amount paid to agent
    archived = db.Column(db.Boolean, default=False)  # True = old historical, hidden from My Business
    is_import_duplicate = db.Column(db.Boolean, default=False)  # True = confirmed import dup, PERMANENT — never reset
    division = db.Column(db.String(50))               # 'Commercial' or 'Residential' — stored in DB
    fub_id = db.Column(db.String(50))
    docusign_id = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # ── Computed Properties (CTE formula parity) ─────────────────────────────

    @property
    def dom(self):
        """Days on Market: today - mls_live_date only.
        No MLS live date = not yet on market, so no DOM."""
        from datetime import date
        if not self.mls_live_date:
            return None
        end = self.close_date or date.today()
        return (end - self.mls_live_date).days

    @property
    def dsc(self):
        """Days Since Close: close_date → today."""
        from datetime import date
        if not self.close_date:
            return None
        return (date.today() - self.close_date).days

    @property
    def exp_in(self):
        """Days until expiry: today → expiry_date."""
        from datetime import date
        if not self.expiry_date:
            return None
        return (self.expiry_date - date.today()).days

    @property
    def up_closing(self):
        """Days until projected close: today → projected_close_date."""
        from datetime import date
        if not self.projected_close_date:
            return None
        return (self.projected_close_date - date.today()).days

    @property
    def company_dollar(self):
        """CO$ formula — matches CTE Net Income column:
        GCI + Bonus + TxFee − Referral − all agent GCIs − E&O
        (BrokerSplit, FranchiseSplit, Donation, Other come off in income_1099)
        """
        if not self.gci:
            return None
        deductions = sum(filter(None, [
            self.primary_agent_gci,
            self.secondary_agent_gci,
            self.member3_gci,
            self.member4_gci,
            self.referral_fee,
            self.eo_fee,
        ]))
        additions = sum(filter(None, [
            self.bonus,
            self.transaction_fee,
        ]))
        return round(self.gci + additions - deductions, 2)

    @property
    def income_1099(self):
        """CTE '1099 Income' formula:
        Company Dollar − BrokerSplit − FranchiseSplit − E&O − Donation − Other
        """
        cd = self.company_dollar
        if cd is None:
            return None
        deductions = sum(filter(None, [
            self.broker_split,
            self.franchise_split,
            self.eo_fee,
            self.donation,
            self.other_fee,
        ]))
        return round(cd - deductions, 2)

    def __repr__(self):
        return f'<Transaction {self.address} - {self.status}>'


class LeadGenLog(db.Model):
    __tablename__ = 'lead_gen_log'
    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=False)
    log_date = db.Column(db.Date, nullable=False)
    hours = db.Column(db.Float, default=0.0)
    dials = db.Column(db.Integer, default=0)
    contacts = db.Column(db.Integer, default=0)
    nurtures = db.Column(db.Integer, default=0)
    listing_appts_set = db.Column(db.Integer, default=0)
    listing_appts_held = db.Column(db.Integer, default=0)
    listings_signed = db.Column(db.Integer, default=0)
    buyer_appts_set = db.Column(db.Integer, default=0)
    buyer_appts_held = db.Column(db.Integer, default=0)
    buyers_signed = db.Column(db.Integer, default=0)
    untyped_appts = db.Column(db.Integer, default=0)
    written_offers = db.Column(db.Integer, default=0)
    showings = db.Column(db.Integer, default=0)
    open_houses = db.Column(db.Integer, default=0)
    lead_source = db.Column(db.String(50))  # FSBOs, Expireds, Sphere, etc.
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<LeadGenLog {self.agent.name} {self.log_date}>'


class BusinessPlan(db.Model):
    __tablename__ = 'business_plan'
    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    listing_unit_goal = db.Column(db.Integer, default=0)
    buyer_unit_goal = db.Column(db.Integer, default=0)
    total_unit_goal = db.Column(db.Integer, default=0)
    gci_goal = db.Column(db.Float, default=0.0)
    avg_sale_price = db.Column(db.Float, default=0.0)
    listing_comm_pct = db.Column(db.Float, default=0.03)
    buyer_comm_pct = db.Column(db.Float, default=0.03)
    split_pct = db.Column(db.Float, default=0.0)
    notes = db.Column(db.Text)
    submitted_by = db.Column(db.String(100))  # agent self-submit name
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Funnel goal fields (Set -> Held -> Signed), pre-filled from blended
    # agent/company conversion-rate defaults, editable/overridable per agent.
    # Rates stored as decimal fractions (0.75 = 75%), same convention as
    # listing_comm_pct/buyer_comm_pct above.
    listing_appts_set_goal = db.Column(db.Integer, default=0)
    listing_held_rate = db.Column(db.Float)
    listing_signed_rate = db.Column(db.Float)
    listing_close_rate = db.Column(db.Float)
    buyer_appts_set_goal = db.Column(db.Integer, default=0)
    buyer_held_rate = db.Column(db.Float)
    buyer_signed_rate = db.Column(db.Float)
    buyer_close_rate = db.Column(db.Float)

    def __repr__(self):
        return f'<BusinessPlan {self.agent.name} {self.year}>'


class ConversionLead(db.Model):
    """Canonical person-level lead used for agent × source conversion reporting."""
    __tablename__ = 'conversion_leads'
    __table_args__ = (
        db.Index('ix_conversion_leads_received', 'lead_received_at'),
        db.Index('ix_conversion_leads_original_agent_source', 'original_agent_id', 'original_source'),
        db.Index('ix_conversion_leads_current_agent_source', 'current_agent_id', 'current_source'),
    )

    id = db.Column(db.Integer, primary_key=True)
    fub_person_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    lead_received_at = db.Column(db.DateTime, nullable=False)
    fub_created_at = db.Column(db.DateTime)
    fub_updated_at = db.Column(db.DateTime)

    original_agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)
    current_agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)
    original_fub_user_id = db.Column(db.String(50))
    current_fub_user_id = db.Column(db.String(50))
    original_source = db.Column(db.String(200), default='Unknown', nullable=False)
    original_source_family = db.Column(db.String(100), default='Unknown', nullable=False)
    current_source = db.Column(db.String(200), default='Unknown', nullable=False)
    current_source_family = db.Column(db.String(100), default='Unknown', nullable=False)
    attribution_quality = db.Column(db.String(40), default='current_agent_backfill', nullable=False)

    lead_type = db.Column(db.String(30), default='Team')
    side = db.Column(db.String(30), default='Unknown')
    stage = db.Column(db.String(100))
    deal_status = db.Column(db.String(100))
    is_soi = db.Column(db.Boolean, default=False, nullable=False)
    is_bulk = db.Column(db.Boolean, default=False, nullable=False)

    contacted_at = db.Column(db.DateTime)
    appointment_set_at = db.Column(db.DateTime)
    appointment_held_at = db.Column(db.DateTime)
    signed_at = db.Column(db.DateTime)
    pending_at = db.Column(db.DateTime)
    closed_at = db.Column(db.DateTime)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=True)

    first_seen_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    original_agent = db.relationship('Agent', foreign_keys=[original_agent_id])
    current_agent = db.relationship('Agent', foreign_keys=[current_agent_id])
    transaction = db.relationship('Transaction', foreign_keys=[transaction_id])
    assignments = db.relationship(
        'ConversionAssignment', backref='conversion_lead', lazy='dynamic',
        cascade='all, delete-orphan', order_by='ConversionAssignment.assigned_at'
    )


class ConversionAssignment(db.Model):
    """Observed assignment timeline; events are append-only."""
    __tablename__ = 'conversion_assignments'
    __table_args__ = (
        db.UniqueConstraint(
            'conversion_lead_id', 'fub_user_id', 'assigned_at',
            name='uq_conversion_assignment_observation'
        ),
        db.Index('ix_conversion_assignments_lead_date', 'conversion_lead_id', 'assigned_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    conversion_lead_id = db.Column(
        db.Integer, db.ForeignKey('conversion_leads.id', ondelete='CASCADE'), nullable=False
    )
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)
    fub_user_id = db.Column(db.String(50), nullable=False)
    assigned_at = db.Column(db.DateTime, nullable=False)
    source = db.Column(db.String(40), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    agent = db.relationship('Agent', foreign_keys=[agent_id])


class AgentConversionStats(db.Model):
    """Trailing-window funnel conversion rates per agent (Set→Held→Signed→Closed),
    computed nightly by compute_agent_conversion_stats.py. One row per agent,
    plus one row with agent_id=None holding the company-wide baseline used as
    the blend/fallback target for agents with thin sample sizes."""
    __tablename__ = 'agent_conversion_stats'
    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True, unique=True)
    computed_at = db.Column(db.DateTime, default=datetime.utcnow)

    listing_appts_set = db.Column(db.Integer, default=0)
    listing_appts_held = db.Column(db.Integer, default=0)
    listings_signed = db.Column(db.Integer, default=0)
    listings_closed = db.Column(db.Integer, default=0)
    listing_held_rate = db.Column(db.Float)
    listing_signed_rate = db.Column(db.Float)
    listing_close_rate = db.Column(db.Float)

    buyer_appts_set = db.Column(db.Integer, default=0)
    buyer_appts_held = db.Column(db.Integer, default=0)
    buyers_signed = db.Column(db.Integer, default=0)
    buyers_closed = db.Column(db.Integer, default=0)
    buyer_held_rate = db.Column(db.Float)
    buyer_signed_rate = db.Column(db.Float)
    buyer_close_rate = db.Column(db.Float)

    avg_list_price = db.Column(db.Float)
    avg_buy_price = db.Column(db.Float)
    avg_listing_comm_pct = db.Column(db.Float)
    avg_buyer_comm_pct = db.Column(db.Float)

    n_listing_deals = db.Column(db.Integer, default=0)
    n_buyer_deals = db.Column(db.Integer, default=0)

    def __repr__(self):
        return f'<AgentConversionStats agent_id={self.agent_id}>'


class TeamGoal(db.Model):
    """Company-level annual goals — set by admin, independent of agent business plans."""
    __tablename__ = 'team_goals'
    id          = db.Column(db.Integer, primary_key=True)
    year        = db.Column(db.Integer, nullable=False, unique=True)
    gci_goal    = db.Column(db.Float, default=0.0)      # e.g. 3_200_000
    volume_goal = db.Column(db.Float, default=0.0)      # e.g. 100_000_000
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by  = db.Column(db.String(120))              # email of last editor

    def __repr__(self):
        return f'<TeamGoal {self.year} gci={self.gci_goal}>'


class AuditLog(db.Model):
    """Tracks every change made to transactions — who changed what, when, from→to."""
    __tablename__ = 'audit_log'
    id           = db.Column(db.Integer, primary_key=True)
    table_name   = db.Column(db.String(50), nullable=False, default='transactions')
    record_id    = db.Column(db.Integer, nullable=False)   # transaction id
    field_name   = db.Column(db.String(100), nullable=False)
    old_value    = db.Column(db.Text)
    new_value    = db.Column(db.Text)
    changed_by   = db.Column(db.String(120))               # email / username
    changed_at   = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    note         = db.Column(db.String(200))               # optional context

    def __repr__(self):
        return f'<AuditLog {self.table_name}#{self.record_id} {self.field_name}>'


class GLRecipient(db.Model):
    """One mailed CRE Golden Letter recipient with an opaque per-piece QR token."""
    __tablename__ = 'gl_recipients'

    id = db.Column(db.Integer, primary_key=True)
    campaign_slug = db.Column(db.String(80), nullable=False, index=True)
    token_digest = db.Column(db.String(64), nullable=False, unique=True, index=True)
    property_id = db.Column(db.String(50), nullable=False)
    fub_person_id = db.Column(db.String(50), nullable=False, index=True)
    owner_name = db.Column(db.String(200))
    property_address = db.Column(db.String(300), nullable=False)
    city = db.Column(db.String(80))
    vertical = db.Column(db.String(80))
    campaign_tag = db.Column(db.String(120))
    status = db.Column(db.String(20), nullable=False, default='ready', index=True)
    first_engaged_at = db.Column(db.DateTime, index=True)
    last_engaged_at = db.Column(db.DateTime)
    fub_sync_status = db.Column(db.String(30), nullable=False, default='not_started', index=True)
    fub_sync_error = db.Column(db.Text)
    fub_synced_at = db.Column(db.DateTime)
    assigned_user_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('campaign_slug', 'property_id', name='uq_gl_recipient_campaign_property'),
    )


class GLFUBIntent(db.Model):
    """Durable, uniquely keyed external-effect intent for one recipient scan."""
    __tablename__ = 'gl_fub_intents'

    id = db.Column(db.Integer, primary_key=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey('gl_recipients.id'), nullable=False, index=True)
    intent_key = db.Column(db.String(180), nullable=False, unique=True)
    kind = db.Column(db.String(20), nullable=False, index=True)
    state = db.Column(db.String(20), nullable=False, default='pending', index=True)
    attempt_id = db.Column(db.String(36), nullable=True)
    claimed_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    recipient = db.relationship('GLRecipient', backref=db.backref('fub_intents', lazy=True))


class GLScan(db.Model):
    """Auditable CRE GL interactions. Invalid rows remain retained but excluded."""
    __tablename__ = 'gl_scans'
    id           = db.Column(db.Integer, primary_key=True)
    slug         = db.Column(db.String(80), nullable=False, index=True)
    city         = db.Column(db.String(80))
    vertical     = db.Column(db.String(80))
    event_type   = db.Column(db.String(20), nullable=False)
    name         = db.Column(db.String(120))
    phone        = db.Column(db.String(30))
    address      = db.Column(db.String(200))
    fub_id       = db.Column(db.String(50))
    fub_status   = db.Column(db.String(30))
    fub_attempt_id = db.Column(db.String(36))
    fub_claimed_at = db.Column(db.DateTime)
    ip           = db.Column(db.String(60))
    user_agent   = db.Column(db.String(300))
    recipient_id = db.Column(db.Integer, db.ForeignKey('gl_recipients.id'), index=True)
    session_hash = db.Column(db.String(64), index=True)
    payload_hash = db.Column(db.String(64))
    quality_status = db.Column(db.String(20), nullable=False, default='unreviewed', index=True)
    quality_reason = db.Column(db.String(80), nullable=False, default='pending_review')
    reviewed_at = db.Column(db.DateTime)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    recipient = db.relationship('GLRecipient', backref=db.backref('events', lazy=True))

    __table_args__ = (
        db.UniqueConstraint('slug', 'event_type', 'session_hash', name='uq_gl_scan_scope_event_session'),
    )

    def __repr__(self):
        return f'<GLScan {self.slug} {self.event_type} {self.quality_status} {self.created_at}>'


class SmsConsentEnrollment(db.Model):
    """Append-only evidence of affirmative TDG Agent Operations SMS consent."""
    __tablename__ = 'sms_consent_enrollments'

    id = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(db.String(36), unique=True, nullable=False, index=True)
    submission_token = db.Column(db.String(64), unique=True, nullable=False)
    full_name = db.Column(db.String(160), nullable=False)
    company_email = db.Column(db.String(254), nullable=False, index=True)
    mobile_number = db.Column(db.String(16), nullable=False, index=True)
    consent_granted = db.Column(db.Boolean, nullable=False, default=True)
    consent_method = db.Column(db.String(30), nullable=False, default='web_form')
    policy_version = db.Column(db.String(20), nullable=False)
    consent_copy_sha256 = db.Column(db.String(64), nullable=False)
    consented_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    ip_address_sha256 = db.Column(db.String(64), nullable=False)
    user_agent = db.Column(db.String(300))

    def __repr__(self):
        return f'<SmsConsentEnrollment receipt={self.receipt_id}>'


class SmsWebhookEvent(db.Model):
    """Sanitized, idempotent evidence received from signed Twilio webhooks."""
    __tablename__ = 'sms_webhook_events'

    id = db.Column(db.Integer, primary_key=True)
    event_key = db.Column(db.String(64), unique=True, nullable=False)
    event_type = db.Column(db.String(20), nullable=False, index=True)
    message_sid = db.Column(db.String(34), nullable=False, index=True)
    message_status = db.Column(db.String(30))
    from_phone_sha256 = db.Column(db.String(64))
    to_phone_sha256 = db.Column(db.String(64))
    body_sha256 = db.Column(db.String(64))
    keyword = db.Column(db.String(20))
    error_code = db.Column(db.String(20))
    received_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class Pipeline(db.Model):
    __tablename__ = 'pipeline'
    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True)
    lead_name = db.Column(db.String(100))
    phone = db.Column(db.String(20))
    email = db.Column(db.String(120))
    address = db.Column(db.String(200))
    lead_date = db.Column(db.Date)
    timeframe = db.Column(db.String(20))  # <10 Days, 10-30 Days, 30-60 Days, 60+ Days
    price_point = db.Column(db.Float)
    source = db.Column(db.String(50))
    lead_type = db.Column(db.String(20))  # Buyer, Seller, Both
    status = db.Column(db.String(30))
    notes = db.Column(db.Text)
    appt_set_date = db.Column(db.Date)
    fub_id = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class GLRoundRobin(db.Model):
    """Tracks round-robin assignment index per FUB CRE group for GL form submissions."""
    __tablename__ = 'gl_round_robin'
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, unique=True, nullable=False)
    next_index = db.Column(db.Integer, default=0, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<GLRoundRobin group={self.group_id} next={self.next_index}>'


class DocEnvelope(db.Model):
    """Tracks every DocuSign envelope sent through the TDG e-sign pipeline."""
    __tablename__ = 'doc_envelopes'
    id               = db.Column(db.Integer, primary_key=True)
    envelope_id      = db.Column(db.String(100), unique=True, nullable=False, index=True)
    doc_type         = db.Column(db.String(50), index=True)   # mutual_release | nda | buyer | listing | cre_listing | commercial_pa | seller_counter | offers_out | addendum | unknown
    source           = db.Column(db.String(20), nullable=False, default='api')           # 'api' | 'personal'
    division         = db.Column(db.String(20), nullable=False, default='Residential')   # 'Residential' | 'CRE'
    subject          = db.Column(db.String(400))
    ds_status        = db.Column(db.String(30), index=True)   # sent | delivered | completed | voided | declined
    stage            = db.Column(db.String(60), index=True)   # awaiting_agent_signature | awaiting_client_signature | completed | voided | declined
    property_address = db.Column(db.String(300))
    party_label      = db.Column(db.String(200))              # "123 Main St" for MR; "ACME Corp" for NDA

    # Agent (signer 1)
    agent_name       = db.Column(db.String(150))
    agent_email      = db.Column(db.String(200))
    agent_status     = db.Column(db.String(30))               # completed | sent | delivered | declined

    # Client / receiving party (signer 2)
    party_name       = db.Column(db.String(150))
    party_email      = db.Column(db.String(200))
    party_status     = db.Column(db.String(30))

    # Second client if present (MR with Buyer 2)
    party2_name      = db.Column(db.String(150))
    party2_email     = db.Column(db.String(200))
    party2_status    = db.Column(db.String(30))

    # Broker / admin CC (Laith on MR)
    broker_name      = db.Column(db.String(150))
    broker_status    = db.Column(db.String(30))

    total_signers    = db.Column(db.Integer, default=1)
    has_two_clients  = db.Column(db.Boolean, default=False)

    # Timestamps from DocuSign
    created_at       = db.Column(db.DateTime, index=True)
    sent_at          = db.Column(db.DateTime)
    completed_at     = db.Column(db.DateTime)
    last_synced_at   = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<DocEnvelope {self.doc_type} {self.envelope_id[:8]}… {self.stage}>'


class ZillowSyncRun(db.Model):
    """One successful or failed import from the private Zillow reporting workbook."""
    __tablename__ = 'zillow_sync_runs'
    id = db.Column(db.Integer, primary_key=True)
    source_run_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    source_started_at = db.Column(db.DateTime)
    source_completed_at = db.Column(db.DateTime)
    imported_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    status = db.Column(db.String(20), nullable=False)
    dashboard_count = db.Column(db.Integer)
    worksheet_count = db.Column(db.Integer)
    row_count = db.Column(db.Integer)
    cell_count = db.Column(db.Integer)
    error = db.Column(db.Text)


class ZillowCompanySnapshot(db.Model):
    """Normalized company-level Zillow metrics for one successful source run."""
    __tablename__ = 'zillow_company_snapshots'
    id = db.Column(db.Integer, primary_key=True)
    source_run_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    snapshot_at = db.Column(db.DateTime, nullable=False, index=True)
    payload_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ZillowAgentSnapshot(db.Model):
    """Normalized per-agent Zillow detail for one source run."""
    __tablename__ = 'zillow_agent_snapshots'
    id = db.Column(db.Integer, primary_key=True)
    source_run_id = db.Column(db.String(64), nullable=False, index=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True, index=True)
    agent_name = db.Column(db.String(150), nullable=False)
    normalized_name = db.Column(db.String(150), nullable=False, index=True)
    snapshot_at = db.Column(db.DateTime, nullable=False, index=True)
    payload_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (
        db.UniqueConstraint('source_run_id', 'normalized_name', name='uq_zillow_agent_run_name'),
    )


class ZillowLeadAlert(db.Model):
    """Audit record for qualifying high-value or target-city Zillow leads."""
    __tablename__ = 'zillow_lead_alerts'
    id = db.Column(db.Integer, primary_key=True)
    fub_event_id = db.Column(db.String(100), unique=True, nullable=False, index=True)
    fub_person_id = db.Column(db.String(50), index=True)
    received_at = db.Column(db.DateTime, nullable=False, index=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True, index=True)
    agent_name = db.Column(db.String(150))
    client_name = db.Column(db.String(200))
    property_address = db.Column(db.String(300))
    city = db.Column(db.String(100))
    price = db.Column(db.Float)
    qualifying_reason = db.Column(db.String(200), nullable=False)
    fub_url = db.Column(db.String(500))
    slack_notified_at = db.Column(db.DateTime)
    slack_message_ts = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ZillowZhlFollowup(db.Model):
    """Evidence audit for the first-showing + 24-hour ZHL conversation standard."""
    __tablename__ = 'zillow_zhl_followups'
    id = db.Column(db.Integer, primary_key=True)
    fub_person_id = db.Column(db.String(50), nullable=False, index=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('agents.id'), nullable=True, index=True)
    agent_name = db.Column(db.String(150))
    client_name = db.Column(db.String(200))
    fub_url = db.Column(db.String(500))
    appointment_id = db.Column(db.String(100), nullable=False)
    first_showing_at = db.Column(db.DateTime, nullable=False, index=True)
    deadline_at = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(40), index=True)
    source_complete = db.Column(db.Boolean, default=False, nullable=False)
    evidence_channel = db.Column(db.String(30))
    evidence_record_id = db.Column(db.String(100))
    evidence_at = db.Column(db.DateTime)
    matched_term = db.Column(db.String(50))
    authored_by = db.Column(db.String(30))
    last_verified_at = db.Column(db.DateTime)
    error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    __table_args__ = (
        db.UniqueConstraint('fub_person_id', 'appointment_id', name='uq_zillow_zhl_person_showing'),
    )

    def __init__(self, **kwargs):
        kwargs.setdefault('source_complete', False)
        super().__init__(**kwargs)
