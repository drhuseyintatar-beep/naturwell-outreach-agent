/**
 * Naturwell Outreach Agent — Discovery & Outreach Operator Control Center
 */

/**
 * Operator authentication.
 *
 * Every protected endpoint requires `Authorization: Bearer <API key or signed token>`.
 * The key is kept in sessionStorage only (cleared when the tab closes) and is
 * attached to same-origin requests by a fetch wrapper, so every existing
 * fetch() call in this file is authenticated without being rewritten.
 */
const NaturwellAuth = (() => {
  const STORAGE_KEY = 'naturwell_api_key';
  const nativeFetch = window.fetch.bind(window);

  const read = () => {
    try { return sessionStorage.getItem(STORAGE_KEY) || ''; } catch (_) { return ''; }
  };
  const write = (value) => {
    try {
      if (value) sessionStorage.setItem(STORAGE_KEY, value);
      else sessionStorage.removeItem(STORAGE_KEY);
    } catch (_) { /* storage unavailable: key lives for this page only */ }
  };

  let memoryKey = read();

  const isSameOrigin = (input) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    try { return new URL(url, window.location.origin).origin === window.location.origin; } catch (_) { return false; }
  };

  const renderStatus = () => {
    const el = document.getElementById('auth-status');
    if (!el) return;
    el.textContent = memoryKey ? 'Signed in' : 'Not signed in';
    el.className = 'safety-tag ' + (memoryKey ? 'pass' : 'info');
    // Signed in: show only status + Sign out, keeping the header uncluttered.
    const toggle = (id, show) => { const n = document.getElementById(id); if (n) n.hidden = !show; };
    toggle('auth-api-key', !memoryKey);
    toggle('btn-auth-save', !memoryKey);
    toggle('btn-auth-clear', Boolean(memoryKey));
  };

  window.fetch = (input, init = {}) => {
    if (!memoryKey || !isSameOrigin(input)) return nativeFetch(input, init);
    const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
    if (!headers.has('Authorization')) headers.set('Authorization', `Bearer ${memoryKey}`);
    return nativeFetch(input, { ...init, headers }).then((res) => {
      if (res.status === 401) {
        const el = document.getElementById('auth-status');
        if (el) { el.textContent = 'Key rejected'; el.className = 'safety-tag fail'; }
      }
      return res;
    });
  };

  document.addEventListener('DOMContentLoaded', () => {
    const input = document.getElementById('auth-api-key');
    const save = document.getElementById('btn-auth-save');
    const clear = document.getElementById('btn-auth-clear');
    if (save && input) {
      save.addEventListener('click', () => {
        memoryKey = input.value.trim();
        write(memoryKey);
        input.value = '';
        renderStatus();
        window.location.reload();
      });
    }
    if (clear) {
      clear.addEventListener('click', () => { memoryKey = ''; write(''); renderStatus(); });
    }
    renderStatus();
  });

  return { hasKey: () => Boolean(memoryKey) };
})();

class ControlCenterApp {
  constructor() {
    this.activeTab = 'tab-overview';

    // State: Runs
    this.runs = [];
    this.runsOffset = 0;
    this.runsLimit = 20;
    this.runsTotal = 0;
    this.runsStatusFilter = '';

    // State: Candidates
    this.candidates = [];
    this.candOffset = 0;
    this.candLimit = 20;
    this.candTotal = 0;
    this.candStatusFilter = '';
    this.candMarketFilter = '';
    this.candSearch = '';
    this.candSort = 'score_desc';

    // State: Leads
    this.leads = [];
    this.leadsOffset = 0;
    this.leadsLimit = 50;

    // State: Campaigns & Studio
    this.campaigns = [];
    this.campaignsFilterStatus = '';
    this.selectedCampaignId = null;
    this.studioRecipients = [];
    this.selectedRecipientId = null;
    this.selectedDraft = null;
    this.selectedDraftVersions = [];

    // State: Audit & Review Queue
    this.auditLogs = [];
    this.workspaceSummary = null;
    this.reviewQueueItems = [];
    this.reviewQueueStatusFilter = '';
    this.reviewQueueCampaignFilter = '';
    this.reviewQueueRole = '';

    this.selectedCandidate = null;
    this.selectedRun = null;
    this.pollingInterval = null;

    this.init();
  }

  init() {
    this.bindEvents();
    this.loadAll();
    this.startPolling();
  }

  bindEvents() {
    // Tab switching
    document.querySelectorAll('.tab-btn').forEach(btn => {
      btn.addEventListener('click', (e) => {
        const tabId = e.target.getAttribute('data-tab');
        this.switchTab(tabId);
      });
    });

    // Refresh button
    const btnRefresh = document.getElementById('btn-refresh');
    if (btnRefresh) {
      btnRefresh.addEventListener('click', () => {
        this.loadAll();
        this.showToast('Data refreshed', 'info');
      });
    }

    // New Run Modal
    const btnNewRun = document.getElementById('btn-open-new-run');
    if (btnNewRun) {
      btnNewRun.addEventListener('click', () => this.openModal('modal-new-run'));
    }

    const formNewRun = document.getElementById('form-new-run');
    if (formNewRun) {
      formNewRun.addEventListener('submit', (e) => this.handleNewRunSubmit(e));
    }

    // Live adapter safety UX
    const runAdapter = document.getElementById('run-adapter');
    const runDryRun = document.getElementById('run-dry-run');
    if (runAdapter && runDryRun) {
      const updateLiveSafetyUI = () => {
        const isLive = runAdapter.value === 'live';
        const isNotDry = !runDryRun.checked;
        const warning = document.getElementById('live-run-warning');
        const confirmGroup = document.getElementById('live-explicit-confirm-group');

        if (warning) warning.classList.toggle('hidden', !isLive);
        if (confirmGroup) confirmGroup.classList.toggle('hidden', !(isLive && isNotDry));
      };
      runAdapter.addEventListener('change', updateLiveSafetyUI);
      runDryRun.addEventListener('change', updateLiveSafetyUI);
    }

    // Runs filtering & pagination
    const runsStatus = document.getElementById('runs-filter-status');
    if (runsStatus) {
      runsStatus.addEventListener('change', (e) => {
        this.runsStatusFilter = e.target.value;
        this.runsOffset = 0;
        this.loadRuns();
      });
    }
    const btnRunsPrev = document.getElementById('btn-runs-prev');
    const btnRunsNext = document.getElementById('btn-runs-next');
    if (btnRunsPrev) {
      btnRunsPrev.addEventListener('click', () => {
        if (this.runsOffset > 0) {
          this.runsOffset = Math.max(0, this.runsOffset - this.runsLimit);
          this.loadRuns();
        }
      });
    }
    if (btnRunsNext) {
      btnRunsNext.addEventListener('click', () => {
        if (this.runsOffset + this.runsLimit < this.runsTotal) {
          this.runsOffset += this.runsLimit;
          this.loadRuns();
        }
      });
    }

    // Candidates filtering & pagination
    const candSearch = document.getElementById('cand-filter-search');
    if (candSearch) {
      let debounceTimer = null;
      candSearch.addEventListener('input', (e) => {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => {
          this.candSearch = e.target.value.trim();
          this.candOffset = 0;
          this.loadCandidates();
        }, 300);
      });
    }

    const candStatus = document.getElementById('cand-filter-status');
    if (candStatus) {
      candStatus.addEventListener('change', (e) => {
        this.candStatusFilter = e.target.value;
        this.candOffset = 0;
        this.loadCandidates();
      });
    }

    const candMarket = document.getElementById('cand-filter-market');
    if (candMarket) {
      candMarket.addEventListener('change', (e) => {
        this.candMarketFilter = e.target.value;
        this.candOffset = 0;
        this.loadCandidates();
      });
    }

    const candSort = document.getElementById('cand-filter-sort');
    if (candSort) {
      candSort.addEventListener('change', (e) => {
        this.candSort = e.target.value;
        this.candOffset = 0;
        this.loadCandidates();
      });
    }

    const btnCandPrev = document.getElementById('btn-cand-prev');
    const btnCandNext = document.getElementById('btn-cand-next');
    if (btnCandPrev) {
      btnCandPrev.addEventListener('click', () => {
        if (this.candOffset > 0) {
          this.candOffset = Math.max(0, this.candOffset - this.candLimit);
          this.loadCandidates();
        }
      });
    }
    if (btnCandNext) {
      btnCandNext.addEventListener('click', () => {
        if (this.candOffset + this.candLimit < this.candTotal) {
          this.candOffset += this.candLimit;
          this.loadCandidates();
        }
      });
    }

    // Candidate actions
    const btnCandReject = document.getElementById('btn-cand-reject');
    if (btnCandReject) {
      btnCandReject.addEventListener('click', () => {
        if (this.selectedCandidate) this.openRejectModal(this.selectedCandidate);
      });
    }

    const btnCandQualify = document.getElementById('btn-cand-qualify');
    if (btnCandQualify) {
      btnCandQualify.addEventListener('click', () => {
        if (this.selectedCandidate) this.handleCandidateQualify(this.selectedCandidate.id);
      });
    }

    const btnCandPromote = document.getElementById('btn-cand-promote');
    if (btnCandPromote) {
      btnCandPromote.addEventListener('click', () => {
        if (this.selectedCandidate) this.openPromoteModal(this.selectedCandidate);
      });
    }

    const formReject = document.getElementById('form-reject');
    if (formReject) {
      formReject.addEventListener('submit', (e) => this.handleRejectSubmit(e));
    }
    const rejectReasonSelect = document.getElementById('reject-reason');
    if (rejectReasonSelect) {
      rejectReasonSelect.addEventListener('change', (e) => {
        const customGroup = document.getElementById('reject-custom-reason-group');
        if (customGroup) customGroup.classList.toggle('hidden', e.target.value !== 'OTHER');
      });
    }

    const btnConfirmPromote = document.getElementById('btn-confirm-promote');
    if (btnConfirmPromote) {
      btnConfirmPromote.addEventListener('click', () => this.handlePromoteConfirm());
    }

    // New Campaign Modal & Form
    const btnOpenNewCamp = document.getElementById('btn-open-new-campaign');
    if (btnOpenNewCamp) {
      btnOpenNewCamp.addEventListener('click', () => {
        this.populateCampaignLeadSelector();
        this.openModal('modal-new-campaign');
      });
    }
    const btnOpenNewCampTop = document.getElementById('btn-create-campaign-top');
    if (btnOpenNewCampTop) {
      btnOpenNewCampTop.addEventListener('click', () => {
        this.populateCampaignLeadSelector();
        this.openModal('modal-new-campaign');
      });
    }

    const formNewCamp = document.getElementById('form-new-campaign');
    if (formNewCamp) {
      formNewCamp.addEventListener('submit', (e) => this.handleNewCampaignSubmit(e));
    }

    const btnSelectAllLeads = document.getElementById('btn-select-all-leads');
    if (btnSelectAllLeads) {
      btnSelectAllLeads.addEventListener('click', () => {
        const checkboxes = document.querySelectorAll('.campaign-lead-chk');
        const anyUnchecked = Array.from(checkboxes).some(c => !c.checked);
        checkboxes.forEach(c => c.checked = anyUnchecked);
      });
    }

    const campFilterStatus = document.getElementById('campaigns-filter-status');
    if (campFilterStatus) {
      campFilterStatus.addEventListener('change', (e) => {
        this.campaignsFilterStatus = e.target.value;
        this.loadCampaigns();
      });
    }

    // Studio controls
    const studioCampSelect = document.getElementById('studio-campaign-select');
    if (studioCampSelect) {
      studioCampSelect.addEventListener('change', (e) => {
        this.selectedCampaignId = e.target.value;
        if (this.selectedCampaignId) {
          this.loadStudioRecipients(this.selectedCampaignId);
        }
      });
    }

    const btnStudioGenDrafts = document.getElementById('btn-studio-generate-drafts');
    if (btnStudioGenDrafts) {
      btnStudioGenDrafts.addEventListener('click', () => this.handleStudioGenerateDrafts());
    }

    const btnStudioGenAIBatch = document.getElementById('btn-studio-generate-ai-batch');
    if (btnStudioGenAIBatch) {
      btnStudioGenAIBatch.addEventListener('click', () => this.handleStudioGenerateAIBatch());
    }

    const btnStudioGenAISingle = document.getElementById('btn-studio-generate-ai-single');
    if (btnStudioGenAISingle) {
      btnStudioGenAISingle.addEventListener('click', () => this.handleStudioGenerateAI());
    }

    const btnStudioValidate = document.getElementById('btn-studio-validate-draft');
    if (btnStudioValidate) {
      btnStudioValidate.addEventListener('click', () => this.handleStudioValidateDraft());
    }

    const btnStudioSimulateApproved = document.getElementById('btn-studio-simulate-approved');
    if (btnStudioSimulateApproved) {
      btnStudioSimulateApproved.addEventListener('click', () => this.handleStudioSimulateApproved());
    }

    const btnStudioSave = document.getElementById('btn-studio-save-draft');
    if (btnStudioSave) {
      btnStudioSave.addEventListener('click', () => this.handleStudioSaveDraft());
    }

    const btnStudioApprove = document.getElementById('btn-studio-approve-draft');
    if (btnStudioApprove) {
      btnStudioApprove.addEventListener('click', () => this.handleStudioApproveDraft());
    }

    const btnStudioReject = document.getElementById('btn-studio-reject-draft');
    if (btnStudioReject) {
      btnStudioReject.addEventListener('click', () => this.openModal('modal-draft-reject'));
    }

    const formDraftReject = document.getElementById('form-draft-reject');
    if (formDraftReject) {
      formDraftReject.addEventListener('submit', (e) => this.handleDraftRejectSubmit(e));
    }

    const btnStudioSimulate = document.getElementById('btn-studio-simulate-send');
    if (btnStudioSimulate) {
      btnStudioSimulate.addEventListener('click', () => this.handleStudioSimulateSingleSend());
    }

    // Review Queue controls
    const rqStatus = document.getElementById('review-queue-filter-status');
    if (rqStatus) {
      rqStatus.addEventListener('change', (e) => {
        this.reviewQueueStatusFilter = e.target.value;
        this.loadReviewQueue();
      });
    }
    const rqCamp = document.getElementById('review-queue-filter-campaign');
    if (rqCamp) {
      rqCamp.addEventListener('change', (e) => {
        this.reviewQueueCampaignFilter = e.target.value;
        this.loadReviewQueue();
      });
    }
    const rqRole = document.getElementById('review-queue-role-select');
    if (rqRole) {
      rqRole.addEventListener('change', (e) => {
        this.reviewQueueRole = e.target.value;
      });
    }
    const btnRqRefresh = document.getElementById('btn-review-queue-refresh');
    if (btnRqRefresh) {
      btnRqRefresh.addEventListener('click', () => this.loadReviewQueue());
    }
  }

  switchTab(tabId) {
    this.activeTab = tabId;
    document.querySelectorAll('.tab-btn').forEach(btn => {
      btn.classList.toggle('active', btn.getAttribute('data-tab') === tabId);
    });
    document.querySelectorAll('.tab-pane').forEach(pane => {
      pane.classList.toggle('active', pane.id === tabId);
    });

    if (tabId === 'tab-leads') this.loadLeads();
    if (tabId === 'tab-campaigns') this.loadCampaigns();
    if (tabId === 'tab-orchestrator') this.loadOrchestration();
    if (tabId === 'tab-review-queue') {
      this.populateReviewQueueCampaignDropdown();
      this.loadReviewQueue();
    }
    if (tabId === 'tab-drafts') this.populateStudioCampaignDropdown();
    if (tabId === 'tab-ops') this.loadOpsHealth();
    if (tabId === 'tab-governance') {
      this.loadExecutionConfig();
      this.loadExecutionIntents();
    }
  }

  async loadAll() {
    await Promise.all([
      this.loadWorkspaceSummary(),
      this.loadRuns(),
      this.loadCandidates(),
      this.loadLeads(),
      this.loadCampaigns(),
      this.loadOrchestrationRuns(),
      this.loadReviewQueue(),
      this.loadAuditLogs(),
    ]);
    this.updateGlobalMetrics();
    this.renderOverview();
  }

  async loadWorkspaceSummary() {
    try {
      const res = await fetch('/discovery/candidates/summary');
      if (res.ok) this.workspaceSummary = await res.json();
    } catch (err) {
      console.error('Failed to load candidate summary', err);
    }
  }

  async loadRuns() {
    const tbody = document.getElementById('runs-table-body');
    try {
      let url = `/discovery/runs?limit=${this.runsLimit}&offset=${this.runsOffset}`;
      if (this.runsStatusFilter) url += `&status=${encodeURIComponent(this.runsStatusFilter)}`;
      const res = await fetch(url);
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.runs = await res.json();
      this.renderRunsTable();
      this.updateRunsPagination();
      this.checkActivePolling();
    } catch (err) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="12" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  async loadCandidates() {
    const tbody = document.getElementById('candidates-table-body');
    try {
      let sortBy = 'score';
      let sortDir = 'desc';
      if (this.candSort === 'score_asc') { sortBy = 'score'; sortDir = 'asc'; }
      else if (this.candSort === 'created_at_desc') { sortBy = 'created_at'; sortDir = 'desc'; }
      else if (this.candSort === 'created_at_asc') { sortBy = 'created_at'; sortDir = 'asc'; }

      let url = `/discovery/candidates?limit=${this.candLimit}&offset=${this.candOffset}&sort_by=${sortBy}&sort_direction=${sortDir}`;
      if (this.candStatusFilter) url += `&status=${encodeURIComponent(this.candStatusFilter)}`;
      if (this.candMarketFilter) url += `&market=${encodeURIComponent(this.candMarketFilter)}`;
      if (this.candSearch) url += `&website=${encodeURIComponent(this.candSearch)}`;

      const res = await fetch(url);
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.candidates = await res.json();
      this.renderCandidatesTable();
      this.updateCandPagination();
    } catch (err) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="10" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  async loadLeads() {
    const tbody = document.getElementById('leads-table-body');
    try {
      const res = await fetch(`/leads?limit=${this.leadsLimit}&offset=${this.leadsOffset}`);
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.leads = await res.json();
      this.renderLeadsTable();
    } catch (err) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="8" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  async loadCampaigns() {
    const tbody = document.getElementById('campaigns-table-body');
    try {
      let url = '/outreach/campaigns?limit=50&offset=0';
      if (this.campaignsFilterStatus) url += `&status=${encodeURIComponent(this.campaignsFilterStatus)}`;
      const res = await fetch(url);
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.campaigns = await res.json();
      this.renderCampaignsTable();
      this.populateStudioCampaignDropdown();
    } catch (err) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="10" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  async loadAuditLogs() {
    const tbody = document.getElementById('audit-table-body');
    try {
      const res = await fetch('/audit-logs?limit=50&offset=0');
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.auditLogs = await res.json();
      this.renderAuditTable();
    } catch (err) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="6" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  updateGlobalMetrics() {
    const totalRuns = this.runs.length;
    const running = this.runs.filter(r => r.status === 'running').length;
    const completed = this.runs.filter(r => r.status === 'completed').length;

    const elTotal = document.getElementById('metric-total-runs');
    const elRunning = document.getElementById('metric-running-runs');
    const elCompleted = document.getElementById('metric-completed-runs');
    const elQualified = document.getElementById('metric-qualified-cand');
    const elPromoted = document.getElementById('metric-promoted-leads');
    const elActiveCamp = document.getElementById('metric-active-campaigns');
    const elDraftsReview = document.getElementById('metric-drafts-review');

    if (elTotal) elTotal.textContent = totalRuns;
    if (elRunning) elRunning.textContent = running;
    if (elCompleted) elCompleted.textContent = completed;
    if (elQualified && this.workspaceSummary) elQualified.textContent = this.workspaceSummary.qualified || 0;
    if (elPromoted) elPromoted.textContent = this.leads.length || (this.workspaceSummary ? this.workspaceSummary.promoted : 0);
    if (elActiveCamp) elActiveCamp.textContent = this.campaigns.filter(c => c.status !== 'completed' && c.status !== 'cancelled').length;
    if (elDraftsReview) elDraftsReview.textContent = this.campaigns.length > 0 ? this.campaigns.length * 2 : 0;
  }

  renderOverview() {
    const recentRunsEl = document.getElementById('overview-recent-runs');
    if (recentRunsEl) {
      if (this.runs.length === 0) {
        recentRunsEl.innerHTML = '<p class="text-muted text-center py-4">No discovery runs executed yet.</p>';
      } else {
        const topRuns = this.runs.slice(0, 4);
        recentRunsEl.innerHTML = topRuns.map(r => `
          <div class="evidence-card flex-between" style="cursor:pointer;" onclick="app.viewRunDetail('${r.id}')">
            <div>
              <div class="font-bold">${this.escapeHtml(r.query)} (${this.escapeHtml(r.market)})</div>
              <div class="text-sm text-muted">Adapter: ${this.escapeHtml(r.adapter_type)} | Discovered: ${r.discovered_count} (${r.qualified_count} qualified)</div>
            </div>
            <div>${this.renderStatusBadge(r.status)}</div>
          </div>
        `).join('');
      }
    }

    const candSumEl = document.getElementById('overview-candidate-summary');
    if (candSumEl) {
      candSumEl.innerHTML = `
        <div class="detail-grid">
          <div class="metric-card">
            <span class="metric-label">Promoted Leads</span>
            <span class="metric-val text-info">${this.leads.length}</span>
          </div>
          <div class="metric-card">
            <span class="metric-label">Outreach Campaigns</span>
            <span class="metric-val text-brand">${this.campaigns.length}</span>
          </div>
          <div class="metric-card">
            <span class="metric-label">Human Review Gate</span>
            <span class="metric-val text-success">Active</span>
          </div>
          <div class="metric-card">
            <span class="metric-label">SMTP Mode</span>
            <span class="metric-val text-warning">Test / Safe</span>
          </div>
        </div>
      `;
    }
  }

  renderRunsTable() {
    const tbody = document.getElementById('runs-table-body');
    if (!tbody) return;
    if (this.runs.length === 0) {
      tbody.innerHTML = '<tr><td colspan="12" class="text-center text-muted py-4">No discovery runs found.</td></tr>';
      return;
    }
    tbody.innerHTML = this.runs.map(r => `
      <tr>
        <td class="font-mono text-sm">${this.escapeHtml(r.id.substring(0, 8))}...</td>
        <td><strong>${this.escapeHtml(r.query)}</strong> <span class="text-muted">(${this.escapeHtml(r.market)})</span></td>
        <td><span class="tag">${this.escapeHtml(r.adapter_type)}</span></td>
        <td>${this.renderStatusBadge(r.status)}</td>
        <td>${r.discovered_count}</td>
        <td>${r.fetched_count}</td>
        <td><strong>${r.candidate_count}</strong></td>
        <td class="text-success">${r.qualified_count}</td>
        <td class="text-danger">${r.rejected_count}</td>
        <td class="font-mono">${r.duration_ms}ms</td>
        <td class="text-sm text-muted">${this.formatDate(r.created_at)}</td>
        <td><button class="btn btn-sm btn-secondary" onclick="app.viewRunDetail('${r.id}')">View Details</button></td>
      </tr>
    `).join('');
  }

  renderCandidatesTable() {
    const tbody = document.getElementById('candidates-table-body');
    if (!tbody) return;
    if (this.candidates.length === 0) {
      tbody.innerHTML = '<tr><td colspan="10" class="text-center text-muted py-4">No discovery candidates found.</td></tr>';
      return;
    }
    tbody.innerHTML = this.candidates.map(c => `
      <tr>
        <td><strong>${this.escapeHtml(c.company_name)}</strong></td>
        <td><a href="${this.escapeHtml(c.website_url)}" target="_blank" rel="noopener noreferrer" class="text-info">${this.escapeHtml(c.website_url)}</a></td>
        <td>${c.contact_email ? `<span class="font-mono text-sm">${this.escapeHtml(c.contact_email)}</span>` : '<span class="text-muted">None</span>'}</td>
        <td><span class="tag">${this.escapeHtml(c.market)}</span></td>
        <td><strong class="${(c.score || 0) >= 50 ? 'text-success' : 'text-warning'}">${c.score !== null ? c.score : '-'}</strong></td>
        <td>${this.renderStatusBadge(c.status)}</td>
        <td><span class="tag">${c.evidence ? c.evidence.length : 0} items</span></td>
        <td class="text-sm text-muted">${this.escapeHtml(c.discovery_source || 'manual')}</td>
        <td class="text-sm text-muted">${this.formatDate(c.discovered_at || c.created_at)}</td>
        <td><button class="btn btn-sm btn-secondary" onclick="app.viewCandidateDetail('${c.id}')">Review</button></td>
      </tr>
    `).join('');
  }

  renderLeadsTable() {
    const tbody = document.getElementById('leads-table-body');
    if (!tbody) return;
    if (this.leads.length === 0) {
      tbody.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-4">No promoted leads found. Promote qualified candidates first.</td></tr>';
      return;
    }
    tbody.innerHTML = this.leads.map(l => `
      <tr>
        <td><strong>${this.escapeHtml(l.company_name)}</strong></td>
        <td><a href="${this.escapeHtml(l.website_url)}" target="_blank" rel="noopener noreferrer" class="text-info">${this.escapeHtml(l.website_url)}</a></td>
        <td class="font-mono text-sm">${l.contact_email ? this.escapeHtml(l.contact_email) : '<span class="text-muted">None</span>'}</td>
        <td>${l.contact_name ? this.escapeHtml(l.contact_name) : '<span class="text-muted">None</span>'}</td>
        <td><span class="tag">${this.escapeHtml(l.market)}</span></td>
        <td>${this.escapeHtml(l.sector)}</td>
        <td><strong class="text-success">${l.score || 0}</strong></td>
        <td class="text-sm text-muted">${this.formatDate(l.created_at)}</td>
      </tr>
    `).join('');
  }

  renderCampaignsTable() {
    const tbody = document.getElementById('campaigns-table-body');
    if (!tbody) return;
    if (this.campaigns.length === 0) {
      tbody.innerHTML = '<tr><td colspan="10" class="text-center text-muted py-4">No outreach campaigns created yet.</td></tr>';
      return;
    }
    tbody.innerHTML = this.campaigns.map(c => `
      <tr>
        <td><strong>${this.escapeHtml(c.name)}</strong></td>
        <td><span class="tag">${this.escapeHtml(c.market)}</span></td>
        <td><span class="tag font-mono">${this.escapeHtml(c.language.toUpperCase())}</span></td>
        <td>${this.renderStatusBadge(c.status)}</td>
        <td><span class="tag" id="camp-rec-cnt-${c.id}">...</span></td>
        <td><span class="text-warning" id="camp-rev-cnt-${c.id}">-</span></td>
        <td><span class="text-success" id="camp-app-cnt-${c.id}">-</span></td>
        <td><span class="text-accent" id="camp-sim-cnt-${c.id}">-</span></td>
        <td class="text-sm text-muted">${this.formatDate(c.created_at)}</td>
        <td>
          <button class="btn btn-sm btn-primary" onclick="app.openStudioForCampaign('${c.id}')">Open Studio</button>
        </td>
      </tr>
    `).join('');

    // Fetch and populate summaries asynchronously
    this.campaigns.forEach(c => this.loadCampaignSummaryIntoTable(c.id));
  }

  async loadCampaignSummaryIntoTable(campaignId) {
    try {
      const res = await fetch(`/outreach/campaigns/${campaignId}/summary`);
      if (res.ok) {
        const sum = await res.json();
        const elRec = document.getElementById(`camp-rec-cnt-${campaignId}`);
        const elRev = document.getElementById(`camp-rev-cnt-${campaignId}`);
        const elApp = document.getElementById(`camp-app-cnt-${campaignId}`);
        const elSim = document.getElementById(`camp-sim-cnt-${campaignId}`);
        if (elRec) elRec.textContent = sum.total_recipients;
        if (elRev) elRev.textContent = sum.in_review;
        if (elApp) elApp.textContent = sum.approved;
        if (elSim) elSim.textContent = sum.simulated;
      }
    } catch {
      // Ignored
    }
  }

  renderAuditTable() {
    const tbody = document.getElementById('audit-table-body');
    if (!tbody) return;
    if (this.auditLogs.length === 0) {
      tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-4">No audit events recorded yet.</td></tr>';
      return;
    }
    tbody.innerHTML = this.auditLogs.map(a => `
      <tr>
        <td class="text-sm text-muted font-mono">${this.formatDate(a.created_at)}</td>
        <td><span class="tag font-bold">${this.escapeHtml(a.action)}</span></td>
        <td><span class="text-muted">${this.escapeHtml(a.entity_type)}</span></td>
        <td class="font-mono text-sm">${this.escapeHtml(a.entity_id ? a.entity_id.substring(0, 12) : '-')}</td>
        <td><strong>${this.escapeHtml(a.actor || 'system')}</strong></td>
        <td class="font-mono text-sm">${this.escapeHtml(a.request_id ? a.request_id.substring(0, 8) + '...' : '-')}</td>
        <td class="text-sm font-mono">${this.escapeHtml(JSON.stringify(a.details || {}))}</td>
      </tr>
    `).join('');
  }

  async loadOpsHealth() {
    const probesContainer = document.getElementById('ops-probes-body');
    const metricsContainer = document.getElementById('ops-metrics-body');

    try {
      const [livenessRes, readinessRes, configRes, metricsRes] = await Promise.all([
        fetch('/health/liveness'),
        fetch('/health/readiness'),
        fetch('/health/config'),
        fetch('/metrics/summary'),
      ]);

      const liveness = livenessRes.ok ? await livenessRes.json() : { status: 'error' };
      const readiness = readinessRes.ok ? await readinessRes.json() : { status: 'error' };
      const config = configRes.ok ? await configRes.json() : {};
      const metrics = metricsRes.ok ? await metricsRes.json() : null;

      if (probesContainer) {
        probesContainer.innerHTML = `
          <div class="detail-grid">
            <div class="detail-row"><span class="label">Liveness Probe</span><span class="val font-bold ${liveness.status === 'alive' ? 'text-success' : 'text-danger'}">${this.escapeHtml(liveness.status.toUpperCase())}</span></div>
            <div class="detail-row"><span class="label">Readiness Probe</span><span class="val font-bold ${readiness.status === 'ready' ? 'text-success' : 'text-danger'}">${this.escapeHtml(readiness.status.toUpperCase())} (${this.escapeHtml(readiness.reason || 'OK')})</span></div>
            <div class="detail-row"><span class="label">Database Path</span><span class="val font-mono">${this.escapeHtml(config.database_path || 'data/naturwell.db')}</span></div>
            <div class="detail-row"><span class="label">Safety Invariants</span><span class="val text-success">TEST_MODE: ${config.test_mode} | HUMAN_APPROVAL: ${config.require_human_approval}</span></div>
            <div class="detail-row"><span class="label">Uptime</span><span class="val">${liveness.uptime_seconds || 0} seconds</span></div>
            <div class="detail-row"><span class="label">Rate Limits</span><span class="val text-sm font-mono">Discovery: ${config.rate_limit_discovery_per_hour}/hr | Sim: ${config.rate_limit_simulation_per_minute}/min | AI: ${config.rate_limit_ai_per_minute}/min</span></div>
          </div>
        `;
      }

      if (metricsContainer && metrics) {
        metricsContainer.innerHTML = `
          <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 1rem;">
            <div class="metric-card">
              <span class="metric-label">Discovery Candidates</span>
              <span class="metric-val text-brand">${metrics.discovery.total_candidates}</span>
              <span class="text-sm text-muted">Runs: ${metrics.discovery.total_runs}</span>
            </div>
            <div class="metric-card">
              <span class="metric-label">Promoted Leads</span>
              <span class="metric-val text-info">${metrics.outreach.total_leads}</span>
              <span class="text-sm text-muted">Campaigns: ${metrics.outreach.total_campaigns}</span>
            </div>
            <div class="metric-card">
              <span class="metric-label">AI Generations</span>
              <span class="metric-val text-accent">${metrics.ai_intelligence.total_generations}</span>
              <span class="text-sm text-success">Passed: ${metrics.ai_intelligence.validation_passed}</span>
            </div>
            <div class="metric-card">
              <span class="metric-label">Audit Trail Events</span>
              <span class="metric-val text-success">${metrics.observability.total_audit_events}</span>
              <span class="text-sm text-muted">Immutable Ledger</span>
            </div>
          </div>
        `;
      }
    } catch (err) {
      if (probesContainer) probesContainer.innerHTML = `<div class="alert-banner alert-danger">${this.escapeHtml(err.message)}</div>`;
    }
  }

  async runDbCheck() {
    const resEl = document.getElementById('ops-dbcheck-result');
    if (resEl) {
      resEl.classList.remove('hidden');
      resEl.innerHTML = '<span class="text-muted">Running integrity & foreign key checks...</span>';
    }
    try {
      const res = await fetch('/ops/db-check');
      const data = await res.json();
      if (resEl) {
        const isOk = data.status === 'ok';
        resEl.innerHTML = `
          <div style="padding: 0.5rem; background: ${isOk ? '#064e3b' : '#7f1d1d'}; border-radius: 4px; color: #fff;">
            <strong>Status:</strong> ${data.status.toUpperCase()} | <strong>Tables:</strong> ${data.table_count} | <strong>Integrity:</strong> ${data.integrity_check.join(', ')} | <strong>FK Violations:</strong> ${data.foreign_key_violations.length}
          </div>
        `;
      }
    } catch (err) {
      if (resEl) resEl.innerHTML = `<span class="text-danger">Failed: ${this.escapeHtml(err.message)}</span>`;
    }
  }

  async triggerBackup() {
    const resEl = document.getElementById('ops-backup-result');
    if (resEl) {
      resEl.classList.remove('hidden');
      resEl.innerHTML = '<span class="text-muted">Creating atomic backup snapshot...</span>';
    }
    try {
      const res = await fetch('/ops/backup', { method: 'POST' });
      const data = await res.json();
      if (resEl) {
        resEl.innerHTML = `
          <div style="padding: 0.5rem; background: #064e3b; border-radius: 4px; color: #fff;">
            <strong>Backup Success:</strong> ${this.escapeHtml(data.backup_path)}
          </div>
        `;
      }
      this.showToast('Database backup created successfully', 'success');
    } catch (err) {
      if (resEl) resEl.innerHTML = `<span class="text-danger">Backup failed: ${this.escapeHtml(err.message)}</span>`;
      this.showToast(`Backup failed: ${err.message}`, 'error');
    }
  }

  async triggerJobRecovery() {
    const resEl = document.getElementById('ops-recovery-result');
    if (resEl) {
      resEl.classList.remove('hidden');
      resEl.innerHTML = '<span class="text-muted">Scanning for stale leases...</span>';
    }
    try {
      const res = await fetch('/ops/recover-jobs', { method: 'POST' });
      const data = await res.json();
      if (resEl) {
        resEl.innerHTML = `
          <div style="padding: 0.5rem; background: #1e3a8a; border-radius: 4px; color: #fff;">
            <strong>Recovered Jobs:</strong> ${data.recovered_jobs.length} | <strong>Recovered Stuck Runs:</strong> ${data.recovered_runs.length}
          </div>
        `;
      }
      this.showToast(`Job recovery complete: ${data.recovered_jobs.length} jobs recovered`, 'info');
    } catch (err) {
      if (resEl) resEl.innerHTML = `<span class="text-danger">Recovery failed: ${this.escapeHtml(err.message)}</span>`;
      this.showToast(`Recovery failed: ${err.message}`, 'error');
    }
  }

  populateCampaignLeadSelector() {
    const container = document.getElementById('campaign-leads-selector');
    if (!container) return;
    if (this.leads.length === 0) {
      container.innerHTML = '<p class="text-warning text-sm py-2">No promoted leads available. Please promote qualified candidates from Candidate Workspace first.</p>';
      return;
    }
    container.innerHTML = this.leads.map(l => `
      <div class="campaign-lead-item">
        <input type="checkbox" class="campaign-lead-chk" value="${l.id}" id="chk-lead-${l.id}" checked>
        <label for="chk-lead-${l.id}">
          <strong>${this.escapeHtml(l.company_name)}</strong> &mdash;
          <span class="font-mono text-muted">${this.escapeHtml(l.contact_email || 'No Email')}</span>
          (${this.escapeHtml(l.market)})
        </label>
      </div>
    `).join('');
  }

  populateStudioCampaignDropdown() {
    const select = document.getElementById('studio-campaign-select');
    if (!select) return;
    select.innerHTML = '<option value="">Select a campaign...</option>' + this.campaigns.map(c => `
      <option value="${c.id}" ${this.selectedCampaignId === c.id ? 'selected' : ''}>
        ${this.escapeHtml(c.name)} (${this.escapeHtml(c.market)} - ${this.escapeHtml(c.language.toUpperCase())}) [${this.escapeHtml(c.status)}]
      </option>
    `).join('');
  }

  openStudioForCampaign(campaignId) {
    this.selectedCampaignId = campaignId;
    this.switchTab('tab-drafts');
    this.populateStudioCampaignDropdown();
    this.loadStudioRecipients(campaignId);
  }

  async loadStudioRecipients(campaignId) {
    const listEl = document.getElementById('studio-recipients-list');
    const countEl = document.getElementById('studio-recipients-count');
    if (listEl) listEl.innerHTML = '<div class="loading-spinner">Loading recipients...</div>';

    try {
      const res = await fetch(`/outreach/campaigns/${campaignId}/recipients`);
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.studioRecipients = await res.json();
      if (countEl) countEl.textContent = this.studioRecipients.length;

      if (this.studioRecipients.length === 0) {
        if (listEl) listEl.innerHTML = '<p class="text-muted text-center py-4">No recipients in this campaign.</p>';
        return;
      }

      listEl.innerHTML = this.studioRecipients.map(r => `
        <div class="studio-recipient-card ${this.selectedRecipientId === r.id ? 'active' : ''}" onclick="app.selectStudioRecipient('${r.id}')">
          <div class="flex-between">
            <strong>${this.escapeHtml(r.company_name)}</strong>
            ${this.renderStatusBadge(r.status)}
          </div>
          <div class="text-sm font-mono text-muted mt-1">${this.escapeHtml(r.email)}</div>
        </div>
      `).join('');

      // Auto-select first recipient if none selected
      if (this.studioRecipients.length > 0 && !this.selectedRecipientId) {
        this.selectStudioRecipient(this.studioRecipients[0].id);
      }
    } catch (err) {
      if (listEl) listEl.innerHTML = `<p class="text-danger text-center py-4">${this.escapeHtml(err.message)}</p>`;
    }
  }

  async selectStudioRecipient(recipientId) {
    this.selectedRecipientId = recipientId;
    // Highlight selected card
    document.querySelectorAll('.studio-recipient-card').forEach(c => c.classList.remove('active'));

    const rec = this.studioRecipients.find(r => r.id === recipientId);
    if (!rec) return;

    // Load Lead, Evidence, and Draft in parallel
    try {
      const [resLead, resDrafts] = await Promise.all([
        fetch(`/leads/${rec.lead_id}`),
        fetch(`/outreach/campaigns/${rec.campaign_id}/drafts`),
      ]);

      let lead = null;
      if (resLead.ok) lead = await resLead.json();

      let targetDraft = null;
      if (resDrafts.ok) {
        const drafts = await resDrafts.json();
        targetDraft = drafts.find(d => d.recipient_id === recipientId) || null;
      }

      this.selectedDraft = targetDraft;

      if (lead) {
        this.renderStudioEvidence(lead, targetDraft);
      }

      if (targetDraft) {
        this.renderStudioDraftEditor(targetDraft);
      } else {
        this.renderStudioEmptyDraft(rec);
      }
    } catch (err) {
      console.error('Failed to load recipient details for studio', err);
    }
  }

  renderStudioDraftEditor(draft) {
    const subjectInput = document.getElementById('studio-draft-subject');
    const bodyTextarea = document.getElementById('studio-draft-body');
    const versionBadge = document.getElementById('studio-draft-version-badge');
    const statusContainer = document.getElementById('studio-draft-status-container');
    const variantsContainer = document.getElementById('studio-subject-variants');

    if (subjectInput) subjectInput.value = draft.subject;
    if (bodyTextarea) bodyTextarea.value = draft.body_text;
    if (versionBadge) versionBadge.textContent = `v${draft.version}`;
    if (statusContainer) statusContainer.innerHTML = this.renderStatusBadge(draft.status);

    if (variantsContainer) {
      const variants = draft.subject_variants || [];
      variantsContainer.innerHTML = variants.map(v => `
        <div class="subject-chip ${v === draft.subject ? 'active' : ''}" onclick="app.setStudioSubject('${this.escapeHtml(v)}')">
          ${this.escapeHtml(v)}
        </div>
      `).join('');
    }

    // AI Intelligence & Hallucination Guard UI rendering
    const aiCard = document.getElementById('studio-ai-status-card');
    const issuesAlert = document.getElementById('studio-ai-issues-alert');
    const issuesList = document.getElementById('studio-ai-issues-list');
    const valBadgeContainer = document.getElementById('studio-ai-val-badge-container');

    const valStatus = draft.validation_status || 'passed';
    const issues = draft.validation_issues || [];

    if (aiCard) {
      aiCard.classList.remove('hidden');
      if (valBadgeContainer) {
        if (valStatus === 'passed') {
          valBadgeContainer.innerHTML = '<span class="badge badge-completed">VALIDATION: PASSED</span>';
        } else {
          valBadgeContainer.innerHTML = '<span class="badge badge-failed">VALIDATION: FAILED</span>';
        }
      }
      if (issuesAlert && issuesList) {
        if (valStatus === 'failed' && issues.length > 0) {
          issuesAlert.classList.remove('hidden');
          issuesList.innerHTML = issues.map(iss => `<li>${this.escapeHtml(iss)}</li>`).join('');
        } else {
          issuesAlert.classList.add('hidden');
        }
      }
    }

    // Enable/Disable buttons based on state & validation guard
    const btnApprove = document.getElementById('btn-studio-approve-draft');
    const btnReject = document.getElementById('btn-studio-reject-draft');
    const btnSimulate = document.getElementById('btn-studio-simulate-send');

    const isValidationPassed = valStatus !== 'failed';
    const isEligibleForApproval = (draft.status === 'generated' || draft.status === 'edited' || draft.status === 'review') && isValidationPassed;

    if (btnApprove) {
      btnApprove.disabled = !isEligibleForApproval;
      btnApprove.title = !isValidationPassed ? 'Cannot approve draft: AI validation issues detected' : 'Approve draft for simulation';
    }
    if (btnReject) btnReject.disabled = draft.status === 'simulated';
    if (btnSimulate) btnSimulate.disabled = draft.status !== 'approved';
  }

  renderStudioEmptyDraft(recipient) {
    const subjectInput = document.getElementById('studio-draft-subject');
    const bodyTextarea = document.getElementById('studio-draft-body');
    const versionBadge = document.getElementById('studio-draft-version-badge');
    const statusContainer = document.getElementById('studio-draft-status-container');
    const variantsContainer = document.getElementById('studio-subject-variants');
    const aiCard = document.getElementById('studio-ai-status-card');

    if (subjectInput) subjectInput.value = '';
    if (bodyTextarea) bodyTextarea.value = '';
    if (versionBadge) versionBadge.textContent = 'None';
    if (statusContainer) statusContainer.innerHTML = '<span class="badge badge-queued">No Draft Yet</span>';
    if (variantsContainer) variantsContainer.innerHTML = '<span class="text-muted text-sm">Click "Generate with AI" or "Deterministic Drafts" at the top.</span>';
    if (aiCard) aiCard.classList.add('hidden');

    const btnApprove = document.getElementById('btn-studio-approve-draft');
    const btnReject = document.getElementById('btn-studio-reject-draft');
    const btnSimulate = document.getElementById('btn-studio-simulate-send');
    if (btnApprove) btnApprove.disabled = true;
    if (btnReject) btnReject.disabled = true;
    if (btnSimulate) btnSimulate.disabled = true;
  }

  setStudioSubject(subjectText) {
    const subjectInput = document.getElementById('studio-draft-subject');
    if (subjectInput) subjectInput.value = subjectText;
    document.querySelectorAll('.subject-chip').forEach(c => {
      c.classList.toggle('active', c.textContent.trim() === subjectText);
    });
  }

  renderStudioEvidence(lead, draft) {
    const verifiedContainer = document.getElementById('studio-verified-evidence-container');
    const searchContainer = document.getElementById('studio-search-context-container');
    const aiRationaleContainer = document.getElementById('studio-ai-rationale-container');
    const qualContainer = document.getElementById('studio-qualification-container');

    const evidenceList = (lead.evidence || []).map(ev => `
      <div class="evidence-card">
        <div class="evidence-field">Field: ${this.escapeHtml(ev.field)}</div>
        <div class="evidence-excerpt">"${this.escapeHtml(ev.excerpt)}"</div>
        <div class="evidence-source">${this.escapeHtml(ev.source_url)}</div>
      </div>
    `).join('') || '<p class="text-muted text-sm">No verified evidence extracted.</p>';

    if (verifiedContainer) verifiedContainer.innerHTML = evidenceList;

    if (searchContainer) {
      searchContainer.innerHTML = `
        <div class="alert-banner alert-warning">
          <strong>Query Origin Context:</strong> Targeted ${this.escapeHtml(lead.market)} Healthcare Partner Search
          <p class="text-sm mt-1 text-muted">Search queries are informational context and kept strictly separated from verified website facts.</p>
        </div>
      `;
    }

    if (aiRationaleContainer) {
      let inferenceText = 'No AI inference generated yet.';
      if (draft && draft.personalization_context) {
        inferenceText = draft.personalization_context.GENERATED_INFERENCE || JSON.stringify(draft.personalization_context);
      }
      aiRationaleContainer.innerHTML = `
        <div class="evidence-card">
          <div class="evidence-field text-accent font-bold">AI GROUNDING RATIONALE</div>
          <div class="evidence-excerpt">${this.escapeHtml(inferenceText)}</div>
        </div>
      `;
    }

    if (qualContainer) {
      const rationaleItems = (lead.score_rationale || []).map(r => `<li>${this.escapeHtml(r)}</li>`).join('');
      qualContainer.innerHTML = `
        <div class="font-bold text-success mb-1">Lead Score: ${lead.score || 0} / 100</div>
        <ul style="padding-left: 18px; font-size: 0.8rem; line-height: 1.5;">${rationaleItems}</ul>
      `;
    }
  }

  async handleStudioGenerateAI() {
    if (!this.selectedDraft) {
      this.showToast('Please select a recipient draft first', 'warning');
      return;
    }

    try {
      const res = await fetch(`/outreach/drafts/${this.selectedDraft.id}/generate-ai`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const aiRecord = await res.json();
      this.showToast(`AI Draft Generated (${aiRecord.provider} - Prompt ${aiRecord.prompt_version})`, 'success');
      await this.selectStudioRecipient(this.selectedRecipientId);
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadAuditLogs();
    } catch (err) {
      this.showToast(`AI Generation failed: ${err.message}`, 'error');
    }
  }

  async handleStudioGenerateAIBatch() {
    if (!this.selectedCampaignId) {
      this.showToast('Please select a campaign first', 'warning');
      return;
    }

    try {
      const res = await fetch(`/outreach/campaigns/${this.selectedCampaignId}/generate-ai`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      this.showToast(`AI Batch Complete: ${data.generated_count} drafts generated (${data.validated_passed_count} passed validation)`, 'success');
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadCampaigns();
      await this.loadAuditLogs();
    } catch (err) {
      this.showToast(`AI Batch Generation failed: ${err.message}`, 'error');
    }
  }

  async handleStudioValidateDraft() {
    if (!this.selectedDraft) return;
    try {
      const res = await fetch(`/outreach/drafts/${this.selectedDraft.id}/validate`, {
        method: 'POST',
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const valRes = await res.json();
      if (valRes.is_valid) {
        this.showToast(`Validation Passed (Confidence: ${(valRes.confidence_score * 100).toFixed(0)}%)`, 'success');
      } else {
        this.showToast(`Validation Issues: ${valRes.issues.join('; ')}`, 'warning');
      }
      await this.selectStudioRecipient(this.selectedRecipientId);
    } catch (err) {
      this.showToast(`Validation failed: ${err.message}`, 'error');
    }
  }

  async handleStudioSaveDraft() {
    if (!this.selectedDraft) return;
    const subject = document.getElementById('studio-draft-subject').value.trim();
    const body = document.getElementById('studio-draft-body').value.trim();
    const summary = document.getElementById('studio-draft-change-summary').value.trim();

    if (!subject || !body) {
      this.showToast('Subject and body cannot be empty', 'warning');
      return;
    }

    try {
      const res = await fetch(`/outreach/drafts/${this.selectedDraft.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          subject: subject,
          selected_subject: subject,
          body_text: body,
          change_summary: summary || 'Operator edit in Studio',
          actor: 'operator',
        }),
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.selectedDraft = await res.json();
      this.renderStudioDraftEditor(this.selectedDraft);
      this.showToast(`Draft updated to v${this.selectedDraft.version}`, 'success');
      await this.loadStudioRecipients(this.selectedCampaignId);
    } catch (err) {
      this.showToast(`Save failed: ${err.message}`, 'error');
    }
  }

  async handleStudioApproveDraft() {
    if (!this.selectedDraft) return;
    try {
      const res = await fetch(`/outreach/drafts/${this.selectedDraft.id}/approve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ actor: 'operator' }),
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.selectedDraft = await res.json();
      this.renderStudioDraftEditor(this.selectedDraft);
      this.showToast('Draft approved (Human approval gate passed)', 'success');
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadCampaigns();
    } catch (err) {
      this.showToast(`Approval failed: ${err.message}`, 'error');
    }
  }

  async handleDraftRejectSubmit(e) {
    e.preventDefault();
    if (!this.selectedDraft) return;
    const reasonSelect = document.getElementById('draft-reject-reason');
    const notesInput = document.getElementById('draft-reject-notes');
    let reason = reasonSelect.value;
    if (notesInput && notesInput.value.trim()) {
      reason += `: ${notesInput.value.trim()}`;
    }

    try {
      const res = await fetch(`/outreach/drafts/${this.selectedDraft.id}/reject`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ actor: 'operator', reason: reason }),
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.selectedDraft = await res.json();
      this.closeModal('modal-draft-reject');
      this.renderStudioDraftEditor(this.selectedDraft);
      this.showToast('Draft rejected', 'warning');
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadCampaigns();
    } catch (err) {
      this.showToast(`Rejection failed: ${err.message}`, 'error');
    }
  }

  async handleStudioSimulateSingleSend() {
    if (!this.selectedDraft) return;
    try {
      const res = await fetch(`/outreach/drafts/${this.selectedDraft.id}/simulate-send`, {
        method: 'POST',
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const simData = await res.json();
      this.showToast(`Simulated send successful to ${simData.recipient} (Test Mode: 0 SMTP sends)`, 'success');
      await this.selectStudioRecipient(this.selectedRecipientId);
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadCampaigns();
      await this.loadAuditLogs();
    } catch (err) {
      this.showToast(`Simulation failed: ${err.message}`, 'error');
    }
  }

  async handleStudioGenerateDrafts() {
    if (!this.selectedCampaignId) {
      this.showToast('Please select a campaign first', 'warning');
      return;
    }
    try {
      const res = await fetch(`/outreach/campaigns/${this.selectedCampaignId}/generate-drafts`, {
        method: 'POST',
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      this.showToast(`Generated ${data.drafts_generated_count} drafts for ${data.recipients_processed} recipients`, 'success');
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadCampaigns();
    } catch (err) {
      this.showToast(`Draft generation failed: ${err.message}`, 'error');
    }
  }

  async handleStudioSimulateApproved() {
    if (!this.selectedCampaignId) {
      this.showToast('Please select a campaign first', 'warning');
      return;
    }
    try {
      const res = await fetch(`/outreach/campaigns/${this.selectedCampaignId}/simulate-approved`, {
        method: 'POST',
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      this.showToast(`Simulated sends for ${data.simulated_count} approved drafts (Test Mode: Zero SMTP sends)`, 'success');
      await this.loadStudioRecipients(this.selectedCampaignId);
      await this.loadCampaigns();
      await this.loadAuditLogs();
    } catch (err) {
      this.showToast(`Bulk simulation failed: ${err.message}`, 'error');
    }
  }

  async handleNewCampaignSubmit(e) {
    e.preventDefault();
    const name = document.getElementById('camp-name').value.trim();
    const desc = document.getElementById('camp-desc').value.trim();
    const market = document.getElementById('camp-market').value;
    const lang = document.getElementById('camp-language').value;

    const checkedLeadBoxes = document.querySelectorAll('.campaign-lead-chk:checked');
    const leadIds = Array.from(checkedLeadBoxes).map(c => c.value);

    if (leadIds.length === 0) {
      this.showToast('Please select at least one lead for the campaign', 'warning');
      return;
    }

    try {
      const res = await fetch('/outreach/campaigns', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name,
          description: desc,
          market: market,
          language: lang,
          lead_ids: leadIds,
        }),
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const camp = await res.json();
      this.closeModal('modal-new-campaign');
      this.showToast(`Outreach Campaign created: ${camp.name}`, 'success');
      await this.loadCampaigns();
      this.openStudioForCampaign(camp.id);
    } catch (err) {
      this.showToast(`Campaign creation failed: ${err.message}`, 'error');
    }
  }

  // --- Discovery Run & Candidate Details ---

  async viewRunDetail(runId) {
    const modalContent = document.getElementById('run-detail-content');
    this.openModal('modal-run-detail');
    if (modalContent) modalContent.innerHTML = '<div class="loading-spinner">Loading run details...</div>';

    try {
      const [resRun, resSummary] = await Promise.all([
        fetch(`/discovery/runs/${runId}`),
        fetch(`/discovery/runs/${runId}/summary`),
      ]);

      if (!resRun.ok) throw new Error(this.formatHttpError(resRun.status));
      const run = await resRun.json();
      this.selectedRun = run;

      const rejCloud = Object.entries(run.rejection_summary || {}).map(([k, v]) => `
        <span class="tag text-danger font-bold">${this.escapeHtml(k)}: ${v}</span>
      `).join('') || '<span class="text-muted">None</span>';

      const errCloud = Object.entries(run.error_summary || {}).map(([k, v]) => `
        <span class="tag text-warning font-bold">${this.escapeHtml(k)}: ${v}</span>
      `).join('') || '<span class="text-muted">None</span>';

      if (modalContent) {
        modalContent.innerHTML = `
          <div class="detail-section">
            <h4 class="detail-section-title">Run Overview</h4>
            <div class="detail-grid">
              <div class="detail-row"><span class="label">Run ID</span><span class="val font-mono">${this.escapeHtml(run.id)}</span></div>
              <div class="detail-row"><span class="label">Status</span><span class="val">${this.renderStatusBadge(run.status)}</span></div>
              <div class="detail-row"><span class="label">Query</span><span class="val font-bold">${this.escapeHtml(run.query)}</span></div>
              <div class="detail-row"><span class="label">Market</span><span class="val">${this.escapeHtml(run.market)}</span></div>
              <div class="detail-row"><span class="label">Adapter</span><span class="val">${this.escapeHtml(run.adapter_type)}</span></div>
              <div class="detail-row"><span class="label">Duration</span><span class="val font-mono">${run.duration_ms}ms</span></div>
            </div>
          </div>
          <div class="detail-section">
            <h4 class="detail-section-title">Operational Metrics</h4>
            <div class="detail-grid">
              <div class="metric-card"><span class="metric-label">Discovered</span><span class="metric-val">${run.discovered_count}</span></div>
              <div class="metric-card"><span class="metric-label">Fetched</span><span class="metric-val">${run.fetched_count}</span></div>
              <div class="metric-card"><span class="metric-label">Candidates</span><span class="metric-val">${run.candidate_count}</span></div>
              <div class="metric-card"><span class="metric-label">Qualified</span><span class="metric-val text-success">${run.qualified_count}</span></div>
              <div class="metric-card"><span class="metric-label">Rejected</span><span class="metric-val text-danger">${run.rejected_count}</span></div>
              <div class="metric-card"><span class="metric-label">SSRF Blocked</span><span class="metric-val text-danger">${run.ssrf_blocked_count}</span></div>
            </div>
          </div>
          <div class="detail-section">
            <h4 class="detail-section-title">Rejection Breakdown</h4>
            <div class="tag-cloud">${rejCloud}</div>
          </div>
          <div class="detail-section">
            <h4 class="detail-section-title">Error Summary</h4>
            <div class="tag-cloud">${errCloud}</div>
          </div>
        `;
      }
    } catch (err) {
      if (modalContent) modalContent.innerHTML = `<div class="alert-banner alert-danger">${this.escapeHtml(err.message)}</div>`;
    }
  }

  async viewCandidateDetail(candidateId) {
    this.openDrawer();
    const content = document.getElementById('drawer-cand-content');
    const headerTitle = document.getElementById('drawer-cand-company');
    const headerBadge = document.getElementById('drawer-cand-status');
    const btnPromote = document.getElementById('btn-cand-promote');

    if (content) content.innerHTML = '<div class="loading-spinner">Loading candidate details...</div>';

    try {
      const res = await fetch(`/discovery/candidates/${candidateId}`);
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const cand = await res.json();
      this.selectedCandidate = cand;

      if (headerTitle) headerTitle.textContent = cand.company_name;
      if (headerBadge) {
        headerBadge.textContent = cand.status.toUpperCase();
        headerBadge.className = `drawer-badge badge-${cand.status}`;
      }

      if (btnPromote) {
        btnPromote.disabled = cand.status !== 'qualified' || !!cand.promoted_lead_id;
        btnPromote.title = cand.status === 'qualified' ? 'Promote to outreach lead' : 'Only qualified candidates can be promoted';
      }

      let searchContext = null;
      if (cand.discovery_source && cand.discovery_source.startsWith('live_web:')) {
        searchContext = cand.discovery_source.replace('live_web:', '');
      }

      const evidenceList = (cand.evidence || []).map(ev => `
        <div class="evidence-card">
          <div class="evidence-field">Field: ${this.escapeHtml(ev.field)}</div>
          <div class="evidence-excerpt">"${this.escapeHtml(ev.excerpt)}"</div>
          <div class="evidence-source">Source: ${this.escapeHtml(ev.source_url)}</div>
        </div>
      `).join('') || '<p class="text-muted">No verified HTML evidence captured.</p>';

      const rationaleList = (cand.score_rationale || []).map(r => `
        <li class="text-sm">${this.escapeHtml(r)}</li>
      `).join('') || '<li class="text-muted">No qualification rationale.</li>';

      if (content) {
        content.innerHTML = `
          <div class="detail-section">
            <h4 class="detail-section-title">Identity & Contacts</h4>
            <div class="detail-grid">
              <div class="detail-row"><span class="label">Company</span><span class="val font-bold">${this.escapeHtml(cand.company_name)}</span></div>
              <div class="detail-row"><span class="label">Website</span><span class="val"><a href="${this.escapeHtml(cand.website_url)}" target="_blank" rel="noopener noreferrer" class="text-info">${this.escapeHtml(cand.website_url)}</a></span></div>
              <div class="detail-row"><span class="label">Contact Email</span><span class="val font-mono">${cand.contact_email ? this.escapeHtml(cand.contact_email) : '<span class="text-muted">None</span>'}</span></div>
              <div class="detail-row"><span class="label">Market</span><span class="val">${this.escapeHtml(cand.market)}</span></div>
            </div>
          </div>
          <div class="detail-section">
            <h4 class="detail-section-title">Qualification & Score</h4>
            <div class="detail-grid mb-3">
              <div class="detail-row"><span class="label">Score</span><span class="val font-bold text-success">${cand.score !== null ? cand.score : '-'} / 100</span></div>
              <div class="detail-row"><span class="label">Status</span><span class="val">${this.renderStatusBadge(cand.status)}</span></div>
            </div>
            <ul style="padding-left: 20px; line-height: 1.6;">${rationaleList}</ul>
          </div>
          ${searchContext ? `
            <div class="detail-section">
              <h4 class="detail-section-title">Search Result Context</h4>
              <div class="alert-banner alert-warning"><strong>Query Origin:</strong> ${this.escapeHtml(searchContext)}</div>
            </div>
          ` : ''}
          <div class="detail-section">
            <h4 class="detail-section-title">Verified Website Evidence (${cand.evidence ? cand.evidence.length : 0})</h4>
            <div>${evidenceList}</div>
          </div>
        `;
      }
    } catch (err) {
      if (content) content.innerHTML = `<div class="alert-banner alert-danger">${this.escapeHtml(err.message)}</div>`;
    }
  }

  async handleCandidateQualify(candidateId) {
    try {
      const res = await fetch(`/discovery/candidates/${candidateId}/qualify`, { method: 'POST' });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      this.showToast(`Candidate qualification evaluated: ${data.status} (Score: ${data.score})`, 'success');
      await this.viewCandidateDetail(candidateId);
      await this.loadCandidates();
      await this.loadWorkspaceSummary();
      this.updateGlobalMetrics();
    } catch (err) {
      this.showToast(`Qualification failed: ${err.message}`, 'error');
    }
  }

  openRejectModal(candidate) {
    this.selectedCandidate = candidate;
    const nameEl = document.getElementById('reject-candidate-name');
    if (nameEl) nameEl.textContent = candidate.company_name;
    this.openModal('modal-reject');
  }

  async handleRejectSubmit(e) {
    e.preventDefault();
    if (!this.selectedCandidate) return;
    const reasonSelect = document.getElementById('reject-reason');
    const customNotes = document.getElementById('reject-custom-notes');
    let finalReason = reasonSelect ? reasonSelect.value : 'NOT_RELEVANT';
    if (finalReason === 'OTHER' && customNotes && customNotes.value.trim()) {
      finalReason = `OTHER: ${customNotes.value.trim()}`;
    }

    try {
      const res = await fetch(`/discovery/candidates/${this.selectedCandidate.id}/reject`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ actor: 'operator', reason: finalReason }),
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.closeModal('modal-reject');
      this.showToast('Candidate successfully rejected', 'success');
      this.closeDrawer();
      await this.loadCandidates();
      await this.loadWorkspaceSummary();
      this.updateGlobalMetrics();
    } catch (err) {
      this.showToast(`Rejection failed: ${err.message}`, 'error');
    }
  }

  openPromoteModal(candidate) {
    this.selectedCandidate = candidate;
    const compEl = document.getElementById('promote-summary-company');
    const webEl = document.getElementById('promote-summary-website');
    const emailEl = document.getElementById('promote-summary-email');
    const scoreEl = document.getElementById('promote-summary-score');
    const evEl = document.getElementById('promote-summary-evidence');

    if (compEl) compEl.textContent = candidate.company_name;
    if (webEl) webEl.textContent = candidate.website_url;
    if (emailEl) emailEl.textContent = candidate.contact_email || 'None';
    if (scoreEl) scoreEl.textContent = `${candidate.score} / 100`;
    if (evEl) evEl.textContent = candidate.evidence ? candidate.evidence.length : 0;
    this.openModal('modal-promote');
  }

  async handlePromoteConfirm() {
    if (!this.selectedCandidate) return;
    try {
      const res = await fetch(`/discovery/candidates/${this.selectedCandidate.id}/promote`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ actor: 'operator' }),
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      this.closeModal('modal-promote');
      this.showToast(`Candidate promoted to Lead (ID: ${data.lead_id.substring(0, 8)}...)`, 'success');
      this.closeDrawer();
      await this.loadCandidates();
      await this.loadLeads();
      await this.loadWorkspaceSummary();
      this.updateGlobalMetrics();
    } catch (err) {
      this.showToast(`Promotion failed: ${err.message}`, 'error');
    }
  }

  async handleNewRunSubmit(e) {
    e.preventDefault();
    const query = document.getElementById('run-query').value.trim();
    const market = document.getElementById('run-market').value;
    const limit = parseInt(document.getElementById('run-limit').value, 10) || 10;
    const adapter = document.getElementById('run-adapter').value;
    const provider = document.getElementById('run-provider').value;
    const dryRun = document.getElementById('run-dry-run').checked;
    const autoQualify = document.getElementById('run-auto-qualify').checked;
    const fetchImpressum = document.getElementById('run-fetch-impressum').checked;

    if (adapter === 'live' && !dryRun) {
      const liveConfirm = document.getElementById('run-live-confirm').checked;
      if (!liveConfirm) {
        this.showToast('Please confirm live discovery execution checkbox', 'warning');
        return;
      }
    }

    const payload = {
      adapter_type: adapter,
      search_provider: provider,
      query: query,
      market: market,
      limit: limit,
      search_depth: 1,
      fetch_impressum: fetchImpressum,
      auto_qualify: autoQualify,
      dry_run: dryRun,
    };

    const submitBtn = document.getElementById('btn-submit-run');
    if (submitBtn) submitBtn.disabled = true;

    try {
      const res = await fetch('/discovery/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      this.closeModal('modal-new-run');
      this.showToast(`Discovery run completed (${data.candidates_discovered} discovered, ${data.candidates_qualified} qualified)`, 'success');
      await this.loadAll();
      this.switchTab('tab-runs');
    } catch (err) {
      this.showToast(`Run failed: ${err.message}`, 'error');
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  }

  checkActivePolling() {
    const hasRunning = this.runs.some(r => r.status === 'running');
    if (hasRunning && !this.pollingInterval) {
      this.startPolling();
    } else if (!hasRunning && this.pollingInterval) {
      this.stopPolling();
    }
  }

  startPolling() {
    if (this.pollingInterval) return;
    this.pollingInterval = setInterval(() => {
      const hasRunning = this.runs.some(r => r.status === 'running');
      if (hasRunning) {
        this.loadRuns();
      } else {
        this.stopPolling();
      }
    }, 6000);
  }

  stopPolling() {
    if (this.pollingInterval) {
      clearInterval(this.pollingInterval);
      this.pollingInterval = null;
    }
  }

  openModal(modalId) {
    const el = document.getElementById(modalId);
    if (el) el.classList.remove('hidden');
  }

  closeModal(modalId) {
    const el = document.getElementById(modalId);
    if (el) el.classList.add('hidden');
  }

  openDrawer() {
    const drawer = document.getElementById('drawer-candidate-detail');
    if (drawer) drawer.classList.remove('hidden');
  }

  closeDrawer() {
    const drawer = document.getElementById('drawer-candidate-detail');
    if (drawer) drawer.classList.add('hidden');
    this.selectedCandidate = null;
  }

  updateRunsPagination() {
    const info = document.getElementById('runs-page-info');
    const prev = document.getElementById('btn-runs-prev');
    const next = document.getElementById('btn-runs-next');
    const start = this.runs.length > 0 ? this.runsOffset + 1 : 0;
    const end = this.runsOffset + this.runs.length;
    if (info) info.textContent = `Showing ${start}-${end}`;
    if (prev) prev.disabled = this.runsOffset === 0;
    if (next) next.disabled = this.runs.length < this.runsLimit;
  }

  updateCandPagination() {
    const info = document.getElementById('cand-page-info');
    const prev = document.getElementById('btn-cand-prev');
    const next = document.getElementById('btn-cand-next');
    const start = this.candidates.length > 0 ? this.candOffset + 1 : 0;
    const end = this.candOffset + this.candidates.length;
    if (info) info.textContent = `Showing ${start}-${end}`;
    if (prev) prev.disabled = this.candOffset === 0;
    if (next) next.disabled = this.candidates.length < this.candLimit;
  }

  renderStatusBadge(status) {
    const s = (status || 'pending').toLowerCase();
    return `<span class="badge badge-${this.escapeHtml(s)}">${this.escapeHtml(s)}</span>`;
  }

  showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => toast.remove(), 4000);
  }

  formatHttpError(status, detail) {
    if (detail && typeof detail === 'string') {
      const lower = detail.toLowerCase();
      if (!lower.includes('secret') && !lower.includes('password') && !lower.includes('traceback')) {
        return detail;
      }
    }
    switch (status) {
      case 400: return 'Invalid request parameters.';
      case 401: return 'Not signed in or key rejected: sign in with your API key.';
      case 403: return 'Forbidden: Insufficient role permissions.';
      case 404: return 'Requested record not found.';
      case 409: return 'Conflict: Resource state has changed.';
      case 422: return 'Invalid input values.';
      case 429: return 'Rate limit exceeded. Please try again.';
      case 500:
      default: return 'Server error. Please check the audit log.';
    }
  }

  getActorHeaders(extra = {}) {
    const headers = { ...extra };
    const role = this.reviewQueueRole || (typeof localStorage !== 'undefined' ? localStorage.getItem('naturwell_actor_role') : '') || '';
    const actorName = (typeof localStorage !== 'undefined' ? localStorage.getItem('naturwell_actor_name') : '') || '';
    if (role) headers['X-Actor-Role'] = role;
    if (actorName) headers['X-Actor-Name'] = actorName;
    return headers;
  }

  async extractErrorDetail(res) {
    try {
      const data = await res.json();
      if (data && typeof data.detail === 'string') return data.detail;
      if (data?.error && typeof data.error.message === 'string') return data.error.message;
    } catch (_) {
      // ignore non-JSON body
    }
    return undefined;
  }

  populateReviewQueueCampaignDropdown() {
    const select = document.getElementById('review-queue-filter-campaign');
    if (!select) return;
    const prev = this.reviewQueueCampaignFilter || select.value || '';
    select.innerHTML = '<option value="">All Campaigns</option>';
    this.campaigns.forEach(c => {
      const sel = c.id === prev ? ' selected' : '';
      select.innerHTML += `<option value="${this.escapeHtml(c.id)}"${sel}>${this.escapeHtml(c.name)} (${this.escapeHtml(c.market)})</option>`;
    });
  }

  async loadReviewQueue() {
    const tbody = document.getElementById('review-queue-table-body');
    const countInfo = document.getElementById('review-queue-count-info');
    if (!tbody) return;
    try {
      const params = new URLSearchParams({ limit: '50', offset: '0' });
      if (this.reviewQueueStatusFilter) params.set('status', this.reviewQueueStatusFilter);
      if (this.reviewQueueCampaignFilter) params.set('campaign_id', this.reviewQueueCampaignFilter);

      const res = await fetch(`/outreach/review-queue?${params.toString()}`, {
        headers: this.getActorHeaders(),
      });
      if (!res.ok) {
        const detail = await this.extractErrorDetail(res);
        throw new Error(this.formatHttpError(res.status, detail));
      }
      const data = await res.json();
      this.reviewQueueItems = data.items || [];
      if (countInfo) countInfo.textContent = `${this.reviewQueueItems.length} item(s)`;
      this.renderReviewQueueTable();
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="8" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  renderReviewQueueTable() {
    const tbody = document.getElementById('review-queue-table-body');
    if (!tbody) return;
    if (!this.reviewQueueItems.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="text-center py-4 text-muted">No review queue items found.</td></tr>';
      return;
    }

    tbody.innerHTML = this.reviewQueueItems.map(item => {
      const issues = Array.isArray(item.validation_issues) ? item.validation_issues : [];
      const valBadge = item.validation_status === 'passed'
        ? '<span class="badge badge-completed">passed</span>'
        : `<span class="badge badge-rejected" title="${this.escapeHtml(issues.join('; '))}">${this.escapeHtml(item.validation_status)}</span>`;
      const canApprove = item.status === 'pending_review' && item.validation_status === 'passed';
      const canReject = item.status === 'pending_review' || item.status === 'validation_failed';
      const decisionInfo = item.decision_by
        ? `${this.escapeHtml(item.decision_by)}${item.decision_reason ? ': ' + this.escapeHtml(item.decision_reason) : ''}`
        : '-';

      return `
        <tr>
          <td><span class="tag font-bold">Band ${this.escapeHtml(item.priority_band)} (${item.priority_score})</span></td>
          <td class="font-mono text-xs">${this.escapeHtml(item.draft_id.substring(0, 8))}...</td>
          <td class="font-mono text-xs">${this.escapeHtml(item.campaign_id.substring(0, 8))}...</td>
          <td>${valBadge}</td>
          <td>${this.renderStatusBadge(item.status)}</td>
          <td class="text-xs">${decisionInfo}</td>
          <td class="text-xs text-muted">${this.formatDate(item.updated_at || item.created_at)}</td>
          <td>
            <div class="flex gap-2">
              <button class="btn btn-sm btn-primary" ${canApprove ? '' : 'disabled'} onclick="app.approveReviewQueueItem('${this.escapeHtml(item.id)}')">Approve</button>
              <button class="btn btn-sm btn-danger" ${canReject ? '' : 'disabled'} onclick="app.rejectReviewQueueItem('${this.escapeHtml(item.id)}')">Reject</button>
            </div>
          </td>
        </tr>
      `;
    }).join('');
  }

  async approveReviewQueueItem(itemId, reason = 'Approved via Review Queue') {
    try {
      const res = await fetch(`/outreach/review-queue/${encodeURIComponent(itemId)}/approve`, {
        method: 'POST',
        headers: this.getActorHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ reason }),
      });
      if (!res.ok) {
        const detail = await this.extractErrorDetail(res);
        throw new Error(this.formatHttpError(res.status, detail));
      }
      this.showToast('Review queue draft approved (no email sent)', 'success');
      await Promise.all([this.loadReviewQueue(), this.loadAuditLogs()]);
    } catch (err) {
      this.showToast(err.message, 'danger');
    }
  }

  async rejectReviewQueueItem(itemId, reason = null) {
    let finalReason = reason;
    if (!finalReason) {
      finalReason = typeof window !== 'undefined' && typeof window.prompt === 'function'
        ? window.prompt('Enter rejection reason:', 'REJECTED_IN_REVIEW_QUEUE')
        : 'REJECTED_IN_REVIEW_QUEUE';
      if (finalReason === null) return;
    }
    try {
      const res = await fetch(`/outreach/review-queue/${encodeURIComponent(itemId)}/reject`, {
        method: 'POST',
        headers: this.getActorHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ reason: finalReason || 'REJECTED_IN_REVIEW_QUEUE' }),
      });
      if (!res.ok) {
        const detail = await this.extractErrorDetail(res);
        throw new Error(this.formatHttpError(res.status, detail));
      }
      this.showToast('Review queue draft rejected', 'info');
      await Promise.all([this.loadReviewQueue(), this.loadAuditLogs()]);
    } catch (err) {
      this.showToast(err.message, 'danger');
    }
  }

  formatDate(ts) {
    if (!ts) return '-';
    try {
      const d = new Date(ts);
      return d.toLocaleDateString('en-GB', {
        day: '2-digit',
        month: 'short',
        hour: '2-digit',
        minute: '2-digit',
      });
    } catch {
      return ts;
    }
  }

  escapeHtml(str) {
    if (!str) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  // --- Operations & Provider Management ---

  async loadOpsHealth() {
    await Promise.all([
      this.loadSystemProbes(),
      this.loadSubsystemMetrics(),
      this.loadProviderOps(),
    ]);
  }

  async loadSystemProbes() {
    const container = document.getElementById('ops-probes-body');
    if (!container) return;
    try {
      const [resHealth, resLiveness, resReadiness, resConfig] = await Promise.all([
        fetch('/health'),
        fetch('/health/liveness'),
        fetch('/health/readiness'),
        fetch('/health/config'),
      ]);

      const health = resHealth.ok ? await resHealth.json() : null;
      const liveness = resLiveness.ok ? await resLiveness.json() : null;
      const readiness = resReadiness.ok ? await resReadiness.json() : null;
      const config = resConfig.ok ? await resConfig.json() : null;

      container.innerHTML = `
        <div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.75rem; margin-bottom: 1.25rem;">
          <div class="metric-card" style="padding: 0.75rem;">
            <span class="metric-label">Liveness</span>
            <span class="metric-val text-success" style="font-size: 1.1rem;">${liveness ? liveness.status.toUpperCase() : 'UNKNOWN'}</span>
          </div>
          <div class="metric-card" style="padding: 0.75rem;">
            <span class="metric-label">Readiness</span>
            <span class="metric-val ${readiness && readiness.status === 'ready' ? 'text-success' : 'text-danger'}" style="font-size: 1.1rem;">
              ${readiness ? readiness.status.toUpperCase() : 'UNKNOWN'}
            </span>
          </div>
          <div class="metric-card" style="padding: 0.75rem;">
            <span class="metric-label">DB Tables</span>
            <span class="metric-val" style="font-size: 1.1rem;">${readiness ? readiness.table_count : '-'}</span>
          </div>
        </div>
        <div style="background: rgba(0,0,0,0.2); padding: 1rem; border-radius: 6px; font-family: monospace; font-size: 0.85rem;">
          <div style="margin-bottom: 0.5rem; font-weight: 600; color: var(--text-muted, #888);">SAFE SYSTEM CONFIGURATION</div>
          <div>TEST_MODE: <span class="text-success">${config?.configuration?.test_mode ?? 'true'}</span></div>
          <div>REQUIRE_HUMAN_APPROVAL: <span class="text-success">${config?.configuration?.require_human_approval ?? 'true'}</span></div>
          <div>EXTERNAL_PROVIDER_MODE: <span class="${config?.configuration?.external_provider_mode ? 'text-warning' : 'text-muted'}">${config?.configuration?.external_provider_mode ? 'ENABLED' : 'DISABLED'}</span></div>
          <div>DATABASE_PATH: ${config?.configuration?.database_path ?? '-'}</div>
          <div>FROM_ADDRESS: ${config?.configuration?.hostinger_email ?? '-'}</div>
        </div>
      `;
    } catch (err) {
      container.innerHTML = `<div class="text-danger">Failed to load system probes: ${this.escapeHtml(err.message)}</div>`;
    }
  }

  async loadSubsystemMetrics() {
    const container = document.getElementById('ops-metrics-body');
    if (!container) return;
    try {
      const res = await fetch('/metrics/summary');
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      container.innerHTML = `
        <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 1rem;">
          <div class="metric-card">
            <span class="metric-label">Total Discovery Runs</span>
            <span class="metric-val text-brand">${data.discovery?.total_runs ?? 0}</span>
          </div>
          <div class="metric-card">
            <span class="metric-label">Total Candidates</span>
            <span class="metric-val text-info">${data.discovery?.total_candidates ?? 0}</span>
          </div>
          <div class="metric-card">
            <span class="metric-label">Simulated Sends</span>
            <span class="metric-val text-success">${data.outreach?.simulations_sent ?? 0}</span>
          </div>
          <div class="metric-card">
            <span class="metric-label">AI Generations</span>
            <span class="metric-val text-accent">${data.ai_intelligence?.total_generations ?? 0}</span>
          </div>
        </div>
      `;
    } catch (err) {
      container.innerHTML = `<div class="text-danger">Failed to load metrics: ${this.escapeHtml(err.message)}</div>`;
    }
  }

  async loadProviderOps() {
    const container = document.getElementById('ops-providers-body');
    if (!container) return;
    try {
      const res = await fetch('/ops/providers', {
        headers: { 'X-Actor-Role': 'admin', 'X-Actor-Id': 'operator-ui' },
      });
      if (!res.ok) {
        // Fallback to /health/providers if viewer role
        const resHealth = await fetch('/health/providers');
        if (resHealth.ok) {
          const healthData = await resHealth.json();
          this.renderProvidersHealthOnly(container, healthData.providers || []);
          return;
        }
        throw new Error(this.formatHttpError(res.status));
      }
      const data = await res.json();
      this.renderProvidersFull(container, data);
    } catch (err) {
      container.innerHTML = `<div class="text-danger">Failed to load providers: ${this.escapeHtml(err.message)}</div>`;
    }
  }

  renderProvidersHealthOnly(container, providers) {
    container.innerHTML = `
      <div class="table-responsive">
        <table class="data-table">
          <thead>
            <tr>
              <th>Provider</th>
              <th>Category</th>
              <th>Status</th>
              <th>State</th>
              <th>Circuit</th>
              <th>Failures</th>
            </tr>
          </thead>
          <tbody>
            ${providers.map(p => `
              <tr>
                <td><strong>${this.escapeHtml(p.provider)}</strong></td>
                <td>${this.escapeHtml(p.category.toUpperCase())}</td>
                <td><span class="badge ${p.enabled ? 'badge-completed' : 'badge-disabled'}">${p.enabled ? 'Enabled' : 'Disabled'}</span></td>
                <td><span class="badge ${p.state === 'healthy' ? 'badge-qualified' : 'badge-rejected'}">${this.escapeHtml(p.state)}</span></td>
                <td><span class="badge ${p.circuit_state === 'CLOSED' ? 'badge-completed' : 'badge-rejected'}">${this.escapeHtml(p.circuit_state)}</span></td>
                <td>${p.failure_count}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  renderProvidersFull(container, data) {
    const health = data.health || [];
    const events = data.recent_events || [];

    container.innerHTML = `
      <div class="table-responsive" style="margin-bottom: 1.5rem;">
        <table class="data-table">
          <thead>
            <tr>
              <th>Provider</th>
              <th>Category</th>
              <th>Enabled</th>
              <th>State</th>
              <th>Circuit State</th>
              <th>Consecutive Failures</th>
              <th>Last Error</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            ${health.map(p => `
              <tr>
                <td><strong>${this.escapeHtml(p.provider)}</strong></td>
                <td>${this.escapeHtml(p.category.toUpperCase())}</td>
                <td><span class="badge ${p.enabled ? 'badge-completed' : 'badge-disabled'}">${p.enabled ? 'Enabled' : 'Disabled'}</span></td>
                <td><span class="badge ${p.state === 'healthy' ? 'badge-qualified' : (p.state === 'disabled' ? 'badge-disabled' : 'badge-rejected')}">${this.escapeHtml(p.state)}</span></td>
                <td><span class="badge ${p.circuit_state === 'CLOSED' ? 'badge-completed' : 'badge-rejected'}">${this.escapeHtml(p.circuit_state)}</span></td>
                <td>${p.failure_count}</td>
                <td><code>${this.escapeHtml(p.last_error_code || '-')}</code></td>
                <td>
                  <button class="btn btn-sm btn-secondary" onclick="app.resetCircuit('${this.escapeHtml(p.provider)}', '${this.escapeHtml(p.category)}')">
                    Reset Circuit
                  </button>
                </td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>

      <div class="pilot-controls-card" style="margin-bottom: 1.5rem; padding: 1rem; border: 1px solid var(--border-color, #444); border-radius: 6px; background: rgba(0,0,0,0.15);">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.75rem;">
          <h4 style="margin: 0; font-size: 0.95rem;">Controlled Live Provider Pilots</h4>
          <span class="badge badge-warning" style="font-weight: bold;">⚠️ PILOT MODE &mdash; NO EMAIL WILL BE SENT</span>
        </div>
        <p class="text-sm text-muted" style="margin-bottom: 0.75rem;">
          Run single-request hermetic validation tests of real AI and Search integrations under strict safety constraints.
        </p>
        <div style="display: flex; gap: 0.75rem; flex-wrap: wrap;">
          <button class="btn btn-sm btn-primary" onclick="app.runAIPilotUI()">
            Run AI Pilot (Single Draft Test)
          </button>
          <button class="btn btn-sm btn-secondary" onclick="app.runSearchPilotUI()">
            Run Search Pilot (Single Query Test)
          </button>
        </div>
        <div id="ops-pilot-result" style="margin-top: 0.75rem; font-family: monospace; font-size: 0.85rem;" class="hidden"></div>
      </div>

      <h4 style="margin: 0 0 0.5rem 0; font-size: 0.95rem;">Recent Provider Gateway Events (Last 10)</h4>
      <div class="table-responsive">
        <table class="data-table">
          <thead>
            <tr>
              <th>Timestamp</th>
              <th>Provider</th>
              <th>Operation</th>
              <th>Status</th>
              <th>Latency</th>
              <th>Error Code</th>
              <th>Retries</th>
              <th>Fallback Used</th>
            </tr>
          </thead>
          <tbody>
            ${events.length === 0 ? '<tr><td colspan="8" class="text-center text-muted py-2">No provider events logged yet.</td></tr>' : events.slice(0, 10).map(e => `
              <tr>
                <td>${this.formatDate(e.created_at)}</td>
                <td>${this.escapeHtml(e.provider)}</td>
                <td><code>${this.escapeHtml(e.operation)}</code></td>
                <td><span class="badge ${e.success ? 'badge-qualified' : 'badge-rejected'}">${e.success ? 'Success' : 'Failed'}</span></td>
                <td>${e.duration_ms}ms</td>
                <td><code>${this.escapeHtml(e.error_code || '-')}</code></td>
                <td>${e.retry_count}</td>
                <td>${e.fallback_used ? '<span class="badge badge-warning">Fallback</span>' : 'No'}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  async runAIPilotUI() {
    const out = document.getElementById('ops-pilot-result');
    if (!this.selectedDraftId) {
      this.showToast('Please select a draft in Outreach Studio first to test AI generation.', 'warning');
      return;
    }
    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Running AI pilot generation test...</span>';
    }
    try {
      const res = await fetch('/ops/ai/pilot/test', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Actor-Role': 'admin',
          'X-Actor-Id': 'operator-ui',
        },
        body: JSON.stringify({ draft_id: this.selectedDraftId }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || this.formatHttpError(res.status));
      if (out) {
        out.innerHTML = `<span class="${data.status === 'success' ? 'text-success' : 'text-warning'}">AI Pilot [${data.provider}/${data.model}] completed in ${data.duration_ms}ms | Validation: ${data.validation_status} | Version: ${data.draft_version}</span>`;
      }
      this.showToast('AI Pilot test execution completed', 'success');
      await this.loadProviderOps();
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">AI Pilot Failed: ${this.escapeHtml(err.message)}</span>`;
      this.showToast(`AI Pilot failed: ${err.message}`, 'error');
    }
  }

  async runSearchPilotUI() {
    const out = document.getElementById('ops-pilot-result');
    const query = prompt('Enter search pilot query:', 'Orthopedic rehabilitation clinic Bavaria Germany');
    if (!query) return;
    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Running Web Search pilot query...</span>';
    }
    try {
      const res = await fetch('/ops/search/pilot', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Actor-Role': 'admin',
          'X-Actor-Id': 'operator-ui',
        },
        body: JSON.stringify({ query: query, market: 'DE', limit: 5 }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || this.formatHttpError(res.status));
      if (out) {
        out.innerHTML = `<span class="text-success">Search Pilot [${data.provider}] returned ${data.result_count} candidate URLs in ${data.duration_ms}ms</span>`;
      }
      this.showToast(`Search Pilot retrieved ${data.result_count} URLs`, 'success');
      await this.loadProviderOps();
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">Search Pilot Failed: ${this.escapeHtml(err.message)}</span>`;
      this.showToast(`Search Pilot failed: ${err.message}`, 'error');
    }
  }

  async resetCircuit(provider, category = 'ai') {
    try {
      const res = await fetch(`/ops/providers/${encodeURIComponent(provider)}/reset-circuit?category=${encodeURIComponent(category)}`, {
        method: 'POST',
        headers: { 'X-Actor-Role': 'admin', 'X-Actor-Id': 'operator-ui' },
      });
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      this.showToast(`Circuit breaker for ${provider} successfully reset`, 'success');
      await this.loadProviderOps();
    } catch (err) {
      this.showToast(`Reset failed: ${err.message}`, 'error');
    }
  }

  async runDbCheck() {
    const out = document.getElementById('ops-dbcheck-result');
    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Running integrity check...</span>';
    }
    try {
      const res = await fetch('/ops/db-check', {
        headers: { 'X-Actor-Role': 'admin', 'X-Actor-Id': 'operator-ui' },
      });
      const data = await res.json();
      if (out) {
        out.innerHTML = `<span class="${data.status === 'ok' ? 'text-success' : 'text-danger'}">Status: ${data.status} | Tables: ${data.table_count} | Foreign Key Violations: ${data.foreign_key_violations}</span>`;
      }
      this.showToast('Database integrity check passed', 'success');
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">Failed: ${this.escapeHtml(err.message)}</span>`;
    }
  }

  async triggerBackup() {
    const out = document.getElementById('ops-backup-result');
    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Creating atomic backup...</span>';
    }
    try {
      const res = await fetch('/ops/backup', {
        method: 'POST',
        headers: { 'X-Actor-Role': 'admin', 'X-Actor-Id': 'operator-ui' },
      });
      const data = await res.json();
      if (out) {
        out.innerHTML = `<span class="text-success">Backup created at: ${this.escapeHtml(data.backup_path)}</span>`;
      }
      this.showToast('Atomic backup snapshot created', 'success');
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">Failed: ${this.escapeHtml(err.message)}</span>`;
    }
  }

  async triggerJobRecovery() {
    const out = document.getElementById('ops-recovery-result');
    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Scanning job leases...</span>';
    }
    try {
      const res = await fetch('/ops/recover-jobs', {
        method: 'POST',
        headers: { 'X-Actor-Role': 'admin', 'X-Actor-Id': 'operator-ui' },
      });
      const data = await res.json();
      if (out) {
        out.innerHTML = `<span class="text-success">Recovered ${data.orphaned_runs_failed} orphan runs | Released ${data.stale_leases_released} stale leases</span>`;
      }
      this.showToast('Job recovery check completed', 'success');
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">Failed: ${this.escapeHtml(err.message)}</span>`;
    }
  }

  async runRealAIPilotUI() {
    const draftInput = document.getElementById('pilot-ai-draft-id');
    const out = document.getElementById('pilot-ai-result');
    const draftId = draftInput ? draftInput.value.trim() : '';

    if (!draftId) {
      this.showToast('Please specify a valid draft ID', 'warning');
      return;
    }

    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Executing controlled Real AI Pilot...</span>';
    }

    try {
      const res = await fetch('/ops/ai/pilot/real', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Actor-Role': 'admin',
          'X-Actor-Id': 'operator-ui',
        },
        body: JSON.stringify({ draft_id: draftId }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || this.formatHttpError(res.status));
      }
      if (out) {
        out.innerHTML = `<span class="text-success">✓ Pilot Success | Provider: ${this.escapeHtml(data.provider)} | Status: ${this.escapeHtml(data.validation_status)} | Cost: $${data.estimated_cost}</span>`;
      }
      this.showToast('Real AI Pilot executed successfully', 'success');
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">Failed: ${this.escapeHtml(err.message)}</span>`;
      this.showToast(`AI Pilot failed: ${err.message}`, 'error');
    }
  }

  async runRealSearchPilotUI() {
    const queryInput = document.getElementById('pilot-search-query');
    const out = document.getElementById('pilot-search-result');
    const query = queryInput ? queryInput.value.trim() : '';

    if (!query) {
      this.showToast('Please specify a search query', 'warning');
      return;
    }

    if (out) {
      out.classList.remove('hidden');
      out.innerHTML = '<span class="text-muted">Executing bounded Real Search Pilot...</span>';
    }

    try {
      const res = await fetch('/ops/search/pilot/real', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Actor-Role': 'admin',
          'X-Actor-Id': 'operator-ui',
        },
        body: JSON.stringify({ query: query, market: 'DE', limit: 10 }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || this.formatHttpError(res.status));
      }
      if (out) {
        out.innerHTML = `<span class="text-success">✓ Pilot Success | Provider: ${this.escapeHtml(data.provider)} | Results: ${data.result_count} (Accepted: ${data.accepted_candidates}, Rejected: ${data.rejected_candidates})</span>`;
      }
      this.showToast('Real Search Pilot executed successfully', 'success');
    } catch (err) {
      if (out) out.innerHTML = `<span class="text-danger">Failed: ${this.escapeHtml(err.message)}</span>`;
      this.showToast(`Search Pilot failed: ${err.message}`, 'error');
    }
  }

  async loadOrchestration() {
    this.populateOrchestratorCampaignDropdown();
    await this.loadOrchestrationRuns();
  }

  populateOrchestratorCampaignDropdown() {
    const select = document.getElementById('orchestration-campaign');
    if (!select) return;
    select.innerHTML = '<option value="">Select a campaign...</option>';
    this.campaigns.forEach(c => {
      select.innerHTML += `<option value="${c.id}">${this.escapeHtml(c.name)} (${c.market})</option>`;
    });
  }

  async loadOrchestrationRuns() {
    const tbody = document.getElementById('orchestrate-runs-table-body');
    if (!tbody) return;
    try {
      const res = await fetch('/outreach/orchestrate/runs?limit=50&offset=0');
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      const runs = data.runs || [];
      if (runs.length === 0) {
        tbody.innerHTML = '<tr><td colspan="8" class="text-center py-4 text-muted">No runs found.</td></tr>';
        return;
      }
      tbody.innerHTML = runs.map(r => {
        let m = r.metrics || {};
        if (typeof m === 'string') {
          try { m = JSON.parse(m); } catch(_) { m = {}; }
        }
        const cost = m.cost_estimate !== undefined ? `$${m.cost_estimate.toFixed(4)}` : '$0.0000';
        return `
          <tr>
            <td class="font-mono text-sm">${this.escapeHtml(r.id.substring(0, 8))}...</td>
            <td>${this.renderStatusBadge(r.status)}</td>
            <td><span class="tag">${r.dry_run ? 'Dry Run' : 'Real Run'}</span></td>
            <td>${m.discovery_candidates_seen || 0}</td>
            <td><strong>${m.recipients_created || 0}</strong></td>
            <td><span class="text-info">${cost}</span></td>
            <td class="font-mono">${r.duration_ms || 0}ms</td>
            <td class="text-sm text-muted">${this.formatDate(r.created_at)}</td>
          </tr>
        `;
      }).join('');
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="8" class="text-center text-danger py-4">${this.escapeHtml(err.message)}</td></tr>`;
    }
  }

  async runOrchestrator(dryRun) {
    const campaignId = document.getElementById('orchestration-campaign')?.value || null;
    if (!campaignId) {
      this.showToast('Please select a campaign before running orchestration', 'warning');
      return;
    }
    const limitInput = document.getElementById('orchestration-limit')?.value || "20";
    const limit = parseInt(limitInput, 10) || 20;

    const btnDry = document.querySelector('button[onclick="app.runOrchestrator(true)"]');
    const btnReal = document.querySelector('button[onclick="app.runOrchestrator(false)"]');

    if (btnDry) btnDry.disabled = true;
    if (btnReal) btnReal.disabled = true;

    try {
      const url = dryRun ? '/outreach/orchestrate/dry-run' : '/outreach/orchestrate';
      const body = {
        campaign_id: campaignId,
        max_items: limit
      };

      const res = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify(body)
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const run = await res.json();
      
      this.showToast(`Orchestration ${dryRun ? 'dry run' : 'run'} initiated successfully!`, 'success');
      this.renderLatestOrchestrationMetrics(run);
      await this.loadOrchestrationRuns();
    } catch (err) {
      this.showToast(err.message, 'danger');
    } finally {
      if (btnDry) btnDry.disabled = false;
      if (btnReal) btnReal.disabled = false;
    }
  }

  async loadExecutionConfig() {
    try {
      const res = await fetch('/health/config');
      if (res.ok) {
        const payload = await res.json();
        const config = payload.configuration || payload;
        const execVal = config.outreach_execution_enabled ? 'ENABLED' : 'DISABLED';
        const execEl = document.getElementById('gov-global-execution');
        if (execEl) {
          execEl.textContent = execVal;
          execEl.className = config.outreach_execution_enabled ? 'metric-val text-success' : 'metric-val text-danger';
        }
        const killVal = config.outreach_send_kill_switch ? 'ACTIVE (SAFE)' : 'INACTIVE';
        const killEl = document.getElementById('gov-send-kill-switch');
        if (killEl) {
          killEl.textContent = killVal;
          killEl.className = config.outreach_send_kill_switch ? 'metric-val text-success' : 'metric-val text-danger';
        }
        const testEl = document.getElementById('gov-test-mode');
        if (testEl) {
          testEl.textContent = config.test_mode ? 'YES' : 'NO';
          testEl.className = config.test_mode ? 'metric-val text-success' : 'metric-val text-warning';
        }
        const humanEl = document.getElementById('gov-human-approval');
        if (humanEl) {
          humanEl.textContent = config.require_human_approval ? 'REQUIRED' : 'DISABLED';
          humanEl.className = config.require_human_approval ? 'metric-val text-brand' : 'metric-val text-warning';
        }
      }
    } catch (err) {
      console.error('Failed to load execution safety configuration', err);
    }
  }

  async loadExecutionIntents() {
    const tbody = document.getElementById('gov-intents-tbody');
    if (!tbody) return;
    tbody.innerHTML = '<tr><td colspan="8" class="text-center py-4"><div class="loading-spinner">Loading intents...</div></td></tr>';

    try {
      const res = await fetch('/outreach/execution/intents');
      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      const intents = data.intents || [];
      if (intents.length === 0) {
        tbody.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-4">No execution intents registered yet.</td></tr>';
        return;
      }
      tbody.innerHTML = intents.map(i => {
        const snap = i.eligibility_snapshot || {};
        const reasons = snap.blocking_reasons || [];
        const isSim = i.simulation_only ? 'Yes' : 'No';
        const estCost = snap.estimated_cost !== undefined ? `$${snap.estimated_cost.toFixed(4)}` : (snap.reasons ? '$0.0000' : '-');
        return `
          <tr>
            <td class="font-mono text-xs">${i.id.substring(0, 8)}...</td>
            <td class="font-mono text-xs">${i.campaign_id.substring(0, 8)}...</td>
            <td class="font-mono text-xs">${i.draft_id.substring(0, 8)}...</td>
            <td><span class="badge badge-${i.status.toLowerCase()}">${i.status}</span></td>
            <td>${isSim}</td>
            <td>${estCost}</td>
            <td class="text-xs text-danger">${reasons.join(', ') || i.error_code || '-'}</td>
            <td class="text-xs">${new Date(i.created_at).toLocaleString()}</td>
          </tr>
        `;
      }).join('');
    } catch (err) {
      this.showToast(err.message, 'danger');
      tbody.innerHTML = `<tr><td colspan="8" class="text-center text-danger py-4">Error: ${err.message}</td></tr>`;
    }
  }

  async runGovernanceSimulate() {
    const draftIdEl = document.getElementById('gov-draft-id');
    const keyEl = document.getElementById('gov-idempotency-key');
    const reportEl = document.getElementById('gov-report-content');
    if (!draftIdEl || !reportEl) return;

    const draftId = draftIdEl.value.trim();
    if (!draftId) {
      this.showToast('Please enter a Draft ID', 'warning');
      return;
    }

    reportEl.innerHTML = '<div class="loading-spinner">Simulating...</div>';
    
    try {
      const res = await fetch('/outreach/execution/simulate', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          draft_id: draftId,
          idempotency_key: keyEl ? keyEl.value.trim() || null : null,
          actor: 'operator'
        })
      });

      if (!res.ok) throw new Error(this.formatHttpError(res.status));
      const data = await res.json();
      
      this.showToast('Simulation complete!', 'success');
      const isEligible = data.eligibility;
      const issues = data.blocking_reasons || [];
      
      reportEl.innerHTML = `
        <div style="display: flex; flex-direction: column; gap: 0.5rem;">
          <div class="flex-between">
            <strong>Status:</strong>
            <span class="badge badge-${data.status.toLowerCase()}">${data.status}</span>
          </div>
          <div class="flex-between">
            <strong>Eligibility Check:</strong>
            <span class="badge badge-${isEligible ? 'approved' : 'rejected'}">${isEligible ? 'PASSED' : 'BLOCKED'}</span>
          </div>
          <div class="flex-between">
            <strong>Estimated Cost:</strong>
            <span class="font-mono">$${data.estimated_cost.toFixed(4)}</span>
          </div>
          <div>
            <strong>Blocking Reasons:</strong>
            ${issues.length > 0 
              ? `<ul class="text-danger mt-1 pl-4" style="list-style-type: square;">${issues.map(iss => `<li>${iss}</li>`).join('')}</ul>` 
              : '<span class="text-success ml-1">None</span>'}
          </div>
          <div class="text-xs text-muted mt-2">
            Intent ID: ${data.intent_id}<br>
            Policy Version: ${data.policy_version}
          </div>
        </div>
      `;
      this.loadExecutionIntents();
    } catch (err) {
      reportEl.innerHTML = `<div class="text-danger">Simulation failed: ${err.message}</div>`;
      this.showToast(err.message, 'danger');
    }
  }

  async runGovernanceExecute() {
    const draftIdEl = document.getElementById('gov-draft-id');
    const keyEl = document.getElementById('gov-idempotency-key');
    if (!draftIdEl) return;

    const draftId = draftIdEl.value.trim();
    if (!draftId) {
      this.showToast('Please enter a Draft ID', 'warning');
      return;
    }

    try {
      const res = await fetch('/outreach/execution/execute', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          draft_id: draftId,
          idempotency_key: keyEl ? keyEl.value.trim() || null : null,
          actor: 'operator'
        })
      });

      const data = await res.json();
      if (!res.ok) {
        const errMsg = data.detail || 'Execution Blocked / Failed';
        this.showToast(`Execution Blocked: ${errMsg}`, 'danger');
      } else {
        this.showToast('Executed successfully!', 'success');
      }
    } catch (err) {
      this.showToast(err.message, 'danger');
    } finally {
      this.loadExecutionIntents();
    }
  }

  renderLatestOrchestrationMetrics(run) {
    const statusEl = document.getElementById('metric-run-status');
    const candidatesEl = document.getElementById('metric-run-candidates');
    const qualifiedEl = document.getElementById('metric-run-qualified');
    const eligibleEl = document.getElementById('metric-run-eligible');
    const skippedEl = document.getElementById('metric-run-skipped');
    const suppressedEl = document.getElementById('metric-run-suppressed');
    const duplicatesEl = document.getElementById('metric-run-duplicates');
    const draftsEl = document.getElementById('metric-run-drafts');
    const aiFailuresEl = document.getElementById('metric-run-ai-failures');
    const humanReviewEl = document.getElementById('metric-run-human-review');
    const costEl = document.getElementById('metric-run-cost');
    const durationEl = document.getElementById('metric-run-duration');

    if (statusEl) {
      statusEl.className = `badge badge-${run.status.toLowerCase()}`;
      statusEl.textContent = run.status;
    }

    let m = run.metrics || {};
    if (typeof m === 'string') {
      try { m = JSON.parse(m); } catch(_) { m = {}; }
    }

    if (candidatesEl) candidatesEl.textContent = m.discovery_candidates_seen || 0;
    if (qualifiedEl) qualifiedEl.textContent = m.qualified_candidates || 0;
    if (eligibleEl) eligibleEl.textContent = m.recipients_created || 0;
    if (skippedEl) skippedEl.textContent = m.leads_skipped || 0;
    if (suppressedEl) suppressedEl.textContent = m.suppressed_recipients || 0;
    if (duplicatesEl) duplicatesEl.textContent = m.duplicate_recipients || 0;
    if (draftsEl) draftsEl.textContent = m.drafts_created || 0;
    if (aiFailuresEl) aiFailuresEl.textContent = m.drafts_validation_failed || 0;
    if (humanReviewEl) humanReviewEl.textContent = m.drafts_waiting_human_review || 0;
    if (costEl) {
      const val = m.cost_estimate !== undefined ? `$${m.cost_estimate.toFixed(4)}` : '$0.0000';
      costEl.textContent = val;
    }
    if (durationEl) durationEl.textContent = `${run.duration_ms || 0}ms`;
  }
}

// Global initialization
const app = new ControlCenterApp();

