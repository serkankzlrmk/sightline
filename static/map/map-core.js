// ═══════════════════════════════════════════════════════════════
// map.js — Crisis Map (Leaflet, country cards, GDACS banners) — extracted from app.js
// Loaded via <script> tag after shared.js, before app.js
// ═══════════════════════════════════════════════════════════════

function isWorldMapVisible(container = document.getElementById('world-map')) {
  const panel = document.getElementById('panel-crisis-map');
  if (!container || !panel || !panel.classList.contains('active')) return false;
  const rect = container.getBoundingClientRect();
  return rect.width >= 100 && rect.height >= 100;
}

function saveWorldMapView() {
  if (!leafletMap || !isWorldMapVisible()) return;
  try {
    const center = leafletMap.getCenter();
    window.__savedMapView = { lat: center.lat, lng: center.lng, zoom: leafletMap.getZoom() };
  } catch { /* map not ready */ }
}

window.saveWorldMapView = saveWorldMapView;

function restoreWorldMapView() {
  const view = window.__savedMapView;
  if (!leafletMap || !view || !isWorldMapVisible()) return;
  try {
    // Keep the exact user location/zoom after the panel gets its real size.
    leafletMap.setView([view.lat, view.lng], view.zoom, { animate: false });
  } catch { /* map not ready */ }
}

window.restoreWorldMapView = restoreWorldMapView;

function scheduleWorldMapResize() {
  if (!leafletMap || !isWorldMapVisible()) return;
  if (leafletResizeFrame) cancelAnimationFrame(leafletResizeFrame);
  leafletResizeFrame = requestAnimationFrame(() => {
    leafletResizeFrame = 0;
    if (leafletMap && isWorldMapVisible()) {
      leafletMap.invalidateSize({ animate: false, pan: false });
      restoreWorldMapView();
    }
  });
}

function observeWorldMapSize(container) {
  if (leafletResizeObserver || typeof ResizeObserver === 'undefined') return;
  leafletResizeObserver = new ResizeObserver(() => scheduleWorldMapResize());
  leafletResizeObserver.observe(container);
}

function initWorldMap() {
  const container = document.getElementById('world-map');
  if (!container) return;

  // Leaflet calculates its internal grid from the container's first size.
  // Never initialize it inside a hidden (0 x 0) tab.
  if (!isWorldMapVisible(container)) return;

  if (typeof L === 'undefined') {
    container.innerHTML = '<div class="center-loading dash-weekly-loading">Loading map…</div>';
    let retries = 0;
    const tryInit = () => {
      if (typeof L !== 'undefined') {
        initWorldMap();
      } else if (retries < 10) {
        retries++;
        setTimeout(tryInit, 500);
      } else {
        container.innerHTML = '<div class="center-loading dash-weekly-loading">Map unavailable. Please refresh.</div>';
      }
    };
    setTimeout(tryInit, 500);
    return;
  }

  if (leafletMap) {
    updateMapMarkers();
    scheduleWorldMapResize();
    setTimeout(restoreWorldMapView, 80);
    return;
  }

  try {
    leafletMap = L.map(container, {
      center: [20, 15],
      zoom: 3,
      minZoom: 3,
      maxZoom: 8,
      zoomControl: true,
      attributionControl: false,
      worldCopyJump: true,
      scrollWheelZoom: true,
      doubleClickZoom: true,
      dragging: true,
      touchZoom: true,
    });

    // Basemap tiles with automatic fallback. CARTO raster basemaps require an
    // API key since Aug 2026 — keyless requests return a 200 PNG watermark
    // ("API key required"), which is why zooming showed watermark tiles.
    // Provider order comes from window.__mapBasemap (static/map/map-config.js):
    // with a CARTO key, CARTO first; without one, OSM first (keyless, reliable).
    //
    // Visual style: Esri Light Gray Canvas is the PRIMARY look — a minimal,
    // low-detail basemap (no labels, no borders, no POIs) that lets the crisis
    // markers do the talking. OSM stays as the fallback (keyless, but busier:
    // dense labels, borders, place names).
    const cartoKey = (window.__mapBasemap && window.__mapBasemap.cartoKey) || '';
    const esriLightGray = {
      url: 'https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}',
      options: {
        attribution: '&copy; <a href="https://www.esri.com/">Esri</a>, Maxar, Earthstar Geographics',
        maxZoom: 16,
      },
    };
    const TILE_PROVIDERS = cartoKey
      ? [
          {
            url: `https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png?key=${encodeURIComponent(cartoKey)}`,
            options: {
              attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> &copy; <a href="https://carto.com/attributions">CARTO</a>',
              subdomains: 'abcd',
              maxZoom: 19,
            },
          },
          esriLightGray,
        ]
      : [
          esriLightGray,
          {
            url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
            options: {
              attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
              maxZoom: 19,
            },
          },
        ];

    function addTileLayerWithFallback(map, index) {
      if (index >= TILE_PROVIDERS.length) return;
      const provider = TILE_PROVIDERS[index];
      const layer = L.tileLayer(provider.url, provider.options).addTo(map);
      let failed = 0;
      layer.on('tileerror', () => {
        failed += 1;
        // After a few failed tiles, switch to the next provider
        if (failed >= 3 && index < TILE_PROVIDERS.length - 1) {
          map.removeLayer(layer);
          addTileLayerWithFallback(map, index + 1);
        }
      });
    }
    addTileLayerWithFallback(leafletMap, 0);

    // No scroll interception — let Leaflet handle zoom natively
    observeWorldMapSize(container);
    scheduleWorldMapResize();
  } catch (err) {
    console.error('[map] Leaflet init error:', err);
    container.innerHTML = '<div class="center-loading dash-weekly-loading">Map unavailable.</div>';
    return;
  }

  updateMapMarkers();
}

let leafletMarkerGroup = null;   // L.FeatureGroup for all markers (efficient batch ops)
let mapMarkerFilter = 'all';

const gdacsColors = { Red: '#ef4444', Orange: '#f59e0b', Green: '#22c55e' };

function currentAlerts(country, now = Date.now()) {
  const day = Math.floor(now / 86400000);
  return (Array.isArray(country?.gdacs_alerts) ? country.gdacs_alerts : []).filter(a =>
    a && Object.hasOwn(gdacsColors, a.alert_level) &&
    Math.floor(Date.parse(a.from_date) / 86400000) <= day &&
    Math.floor(Date.parse(a.to_date) / 86400000) >= day
  ).sort((a, b) => Object.keys(gdacsColors).indexOf(a.alert_level) - Object.keys(gdacsColors).indexOf(b.alert_level));
}

function countryHasActiveAlert(country) {
  return currentAlerts(country).length > 0;
}

function updateMapContextStats(countries, visibleCountries = countries) {
  const visibleEl = document.getElementById('map-visible-count');
  const alertEl = document.getElementById('map-alert-count');
  const alertCount = visibleCountries.filter(countryHasActiveAlert).length;
  if (visibleEl) visibleEl.textContent = visibleCountries.length.toLocaleString();
  if (alertEl) alertEl.textContent = alertCount.toLocaleString();

  const alertFilter = document.querySelector('[data-filter-count="alerts"]');
  const highFilter = document.querySelector('[data-filter-count="high"]');
  if (alertFilter) alertFilter.textContent = countries.filter(countryHasActiveAlert).length;
  if (highFilter) highFilter.textContent = countries.filter(c => c.severity === 'high').length;
}

// A09 M3: Optional verified indicator layer state (defaults off)
let mapIndicatorLayer = '';
let mapIndicatorData = null;
let mapIndicatorByCountry = {};

async function setMapIndicatorLayer(layer) {
  mapIndicatorLayer = (layer || '').trim();
  const metaEl = document.getElementById('map-indicator-meta');
  if (!mapIndicatorLayer) {
    mapIndicatorData = null;
    mapIndicatorByCountry = {};
    if (metaEl) { metaEl.textContent = ''; metaEl.hidden = true; }
    updateMapMarkers();
    return;
  }
  try {
    const resp = await fetch(`/api/map/indicators?layer=${encodeURIComponent(mapIndicatorLayer)}`);
    if (resp.status === 404) {
      const sel = document.getElementById('map-indicator-layer');
      if (sel) sel.hidden = true;
      mapIndicatorLayer = '';
      mapIndicatorData = null;
      mapIndicatorByCountry = {};
      if (metaEl) { metaEl.textContent = ''; metaEl.hidden = true; }
      return;
    }
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const payload = await resp.json();
    mapIndicatorData = payload;
    mapIndicatorByCountry = {};
    (payload.countries || []).forEach(entry => {
      if (entry.country) mapIndicatorByCountry[entry.country.toLowerCase()] = entry;
      if (entry.iso3) mapIndicatorByCountry[entry.iso3.toLowerCase()] = entry;
    });
    if (metaEl && payload.summary) {
      const s = payload.summary;
      const latest = s.latest_as_of_date ? ` · as of ${s.latest_as_of_date}` : '';
      metaEl.textContent = `${s.observed_count} observed · ${s.no_observation_count} no observation (≠ 0)${latest}`;
      metaEl.hidden = false;
    }
    updateMapMarkers();
  } catch (err) {
    console.warn('[map] indicator layer load failed:', err);
    if (metaEl) { metaEl.textContent = 'Verified layer unavailable'; metaEl.hidden = false; }
  }
}
window.setMapIndicatorLayer = setMapIndicatorLayer;

function getCountryIndicatorEntry(crisis) {
  if (!mapIndicatorLayer || !crisis) return null;
  const iso = (crisis.iso3 || '').toLowerCase();
  const name = (crisis.country || '').toLowerCase();
  return (iso && mapIndicatorByCountry[iso]) || (name && mapIndicatorByCountry[name]) || null;
}

function updateMapMarkers() {
  if (!leafletMap || typeof L === 'undefined') return;

  // Remove previous marker group in one shot
  if (leafletMarkerGroup) {
    leafletMap.removeLayer(leafletMarkerGroup);
  }
  leafletMarkerGroup = L.featureGroup();
  leafletMarkers = [];

  const allCrises = Object.values(crisisMapData);
  const crises = allCrises.filter(c => {
    if (mapMarkerFilter === 'alerts') return countryHasActiveAlert(c);
    if (mapMarkerFilter === 'high') return c.severity === 'high';
    return true;
  });
  updateMapContextStats(allCrises, crises);
  const emptyState = document.getElementById('map-empty-state');
  if (emptyState) emptyState.classList.toggle('hidden', crises.length > 0);
  if (!crises.length) return;

  crises.forEach(c => {
    const lat = c.coords?.lat;
    const lng = c.coords?.lng;
    if (!Number.isFinite(lat) || !Number.isFinite(lng) || (lat === 0 && lng === 0)) return;

    const level = currentAlerts(c)[0]?.alert_level;
    // Color hierarchy: Red alert > Orange alert > Chronic high crisis > Green alert > Monitored
    let color = gdacsColors[level] || (c.severity === 'high' ? '#eab308' : '#8493a5');
    let sevClass = level === 'Red' ? 'severity-high' : (level === 'Orange' || c.severity === 'high') ? 'severity-medium' : '';
    let extraStyle = '';

    if (mapIndicatorLayer) {
      const ind = getCountryIndicatorEntry(c);
      if (ind && ind.status === 'observed') {
        color = '#0d9488';
        sevClass = '';
      } else {
        color = '#94a3b8';
        sevClass = '';
        extraStyle = 'opacity:0.42;border:1.5px dashed #475569;';
      }
    }

    const reportCount = Number(c.report_count) || 0;
    const markerSize = Math.min(28, Math.max(16, 16 + Math.sqrt(reportCount) * 0.7));
    const icon = L.divIcon({
      className: 'crisis-marker',
      html: `<div class="crisis-marker-dot ${sevClass}" style="--marker-size:${markerSize}px;background:${color};box-shadow:0 0 6px ${color}aa;${extraStyle}"></div>`,
      iconSize: [markerSize, markerSize],
      iconAnchor: [markerSize / 2, markerSize / 2],
    });

    const marker = L.marker([lat, lng], { icon })
      .on('click', () => openCountryCard(c));

    leafletMarkerGroup.addLayer(marker);
    leafletMarkers.push(marker);
  });

  // Add entire group to map at once
  leafletMarkerGroup.addTo(leafletMap);

  // Only fit bounds on first load, not on zoom/pan
  if (!window._mapBoundsSet) {
    leafletMap.fitBounds(leafletMarkerGroup.getBounds().pad(0.3));
    window._mapBoundsSet = true;
  }
}

function openCountryCard(crisis) {
  const panel = document.getElementById('dash-crisis-panel');
  const countryEl = document.getElementById('dash-crisis-panel-country');
  const bodyEl = document.getElementById('dash-crisis-panel-body');
  if (!panel || !countryEl || !bodyEl) return;

  const tok = window.getIdToken ? window.getIdToken() : '';
  const isAuthed = !!tok;
  const country = crisis.country || '';
  const sevColors = { high: '#ef4444', medium: '#f59e0b', low: '#22c55e' };
  const sevLabels = { high: 'HIGH', medium: 'MEDIUM', low: 'LOW' };
  const color = sevColors[crisis.severity] || '#007AFF';

  // Look up full data from mapCountries
  const fullData = mapCountries[country] || {};

  countryEl.textContent = country;
  bodyEl.scrollTop = 0;

  // Show loading state
  bodyEl.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-muted);">Loading country intelligence...</div>';
  panel.classList.add('open');
  // Note: don't add panel-open class to map — it causes resize/marker lag
  // The crisis panel overlays the map absolutely, no layout shift needed

  // If we have narrative data from /api/map/countries (now always generated
  // deterministically server-side), render the full card immediately.
  if (fullData.narrative || fullData.headline || fullData.sorghum_price) {
    renderCountryCard(bodyEl, fullData, color, sevLabels, isAuthed);
  } else if (isAuthed) {
    // Authed: fetch full country summary
    api('/api/country/' + encodeURIComponent(country) + '/summary')
      .then(r => r.ok ? r.json() : null)
      .then(data => {
        if (!data) {
          renderCrisisPanelContent(bodyEl, crisis, isAuthed, color, sevLabels);
          return;
        }
        renderCountryCard(bodyEl, data, color, sevLabels, isAuthed);
      })
      .catch(() => {
        renderCrisisPanelContent(bodyEl, crisis, isAuthed, color, sevLabels);
      });
  } else {
    // Preview mode: show what we have from map data + register prompt
    renderCrisisPanelContent(bodyEl, crisis, isAuthed, color, sevLabels);
  }
}

function focusMapCountry(country) {
  if (!country || !leafletMap) return false;
  const normalized = country.trim().toLowerCase();
  const match = Object.values(crisisMapData).find(item =>
    String(item?.country || '').trim().toLowerCase() === normalized
  );
  if (!match) return false;
  const lat = Number(match.coords?.lat);
  const lng = Number(match.coords?.lng);
  if (!lat || !lng) return false;
  leafletMap.setView([lat, lng], 5);
  openCountryCard(match);
  return true;
}

window.focusMapCountry = focusMapCountry;

function renderCountryCard(bodyEl, data, color, sevLabels, isAuthed) {
  let html = '';
  const severity = data.severity || 'low';

  const gdacs = currentAlerts(data);
  const topAlert = gdacs[0];
  if (topAlert) {
    const alertColor = gdacsColors[topAlert.alert_level];
    html += `<div class="crisis-gdacs-banner" style="display:flex;align-items:center;gap:10px;background:${alertColor}14;border:1px solid ${alertColor}55;border-left:4px solid ${alertColor};border-radius:8px;padding:10px 12px;margin-bottom:10px;">`;
    html += `<div style="flex-shrink:0;width:34px;height:34px;border-radius:8px;background:${alertColor};color:#fff;display:flex;align-items:center;justify-content:center;font-size:17px;">⚠️</div>`;
    html += `<div style="flex:1;min-width:0;">`;
    html += `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;"><span style="color:${alertColor};font-weight:800;font-size:12px;letter-spacing:.8px;">${esc(topAlert.alert_level || 'ACTIVE')} ALERT</span><span style="font-size:11px;color:var(--text-muted);">${esc(topAlert.event_type || 'Disaster')}</span></div>`;
    html += `<div style="font-size:13px;font-weight:600;color:var(--text);margin-top:2px;">${esc(topAlert.title || '')}</div>`;
    if (topAlert.from_date) html += `<div style="font-size:11px;color:var(--text-muted);margin-top:2px;">${esc(new Date(topAlert.from_date).toISOString().slice(0, 10))}${topAlert.to_date ? ' → ' + esc(new Date(topAlert.to_date).toISOString().slice(0, 10)) : ''}</div>`;
    html += `</div></div>`;
  } else {
    html += '<div class="crisis-meta">No current GDACS alert confirmed in the available data.</div>';
  }

  // Severity badge (compact — informational, not the primary signal)
  html += `<span class="crisis-severity-badge" style="background:${color}1a;color:${color};border:1px solid ${color}44">${sevLabels[severity] || ''} ATTENTION</span>`;

  // Last updated date
  const lastUpdated = data.last_updated || (data.date_range && data.date_range.max_date) || '';
  if (lastUpdated) {
    const dateStr = lastUpdated.length > 10 ? lastUpdated.substring(0, 10) : lastUpdated;
    html += `<div class="crisis-meta" style="margin-bottom:8px;"><span class="crisis-meta-item" style="color:var(--text-muted);font-size:11px;">Updated ${esc(dateStr)}</span>`;
    if (data.report_count) html += `<span class="crisis-meta-item" style="font-size:11px;"><strong>${data.report_count}</strong> reports</span>`;

    // Per-source freshness (HDX / GDACS)
    const freshParts = [];
    if (data.hdx_fetched_at) {
      const daysAgo = Math.floor((Date.now() / 1000 - data.hdx_fetched_at) / 86400);
      freshParts.push(`HDX ${daysAgo <= 0 ? 'today' : daysAgo + 'd ago'}`);
    }
    if (data.gdacs_fetched_at) {
      const daysAgo = Math.floor((Date.now() / 1000 - data.gdacs_fetched_at) / 86400);
      freshParts.push(`GDACS ${daysAgo <= 0 ? 'today' : daysAgo + 'd ago'}`);
    }
    if (freshParts.length) {
      html += `<span class="crisis-meta-item" style="color:var(--text-muted);font-size:11px;">${freshParts.map(esc).join(' · ')}</span>`;
    }
    html += `</div>`;
  }

  const price = data.sorghum_price;
  if (price && Number.isFinite(price.value)) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Sorghum market price</div>
      <strong>${esc(price.value.toLocaleString())} SDG / 3 kg</strong> · median across reporting markets
      <div>${price.period_start ? esc(price.period_start) + ' → ' : ''}${esc(price.period_end)}${price.markets ? ' · ' + esc(price.markets) + ' markets' : ''}</div>
      <a href="https://hapi.humdata.org/api/v2/food-security-nutrition-poverty/food-prices-market-monitor?location_code=SDN" target="_blank" rel="noopener">WFP via HDX HAPI</a></div>`;
  }
  if (data.headline) {
    html += `<div class="crisis-headline">${esc(data.headline)}</div>`;
  }

  // (narrative line removed — same info already shown as chips/sections)

  // Reporting Organizations — straight from DB, no LLM
  if (data.top_sources && data.top_sources.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Reporting Organizations</div>`;
    html += `<div class="country-card-sources">`;
    data.top_sources.slice(0, 5).forEach(s => {
      const name = (typeof s === 'string') ? s : (s.name || '');
      const count = (typeof s === 'string') ? '' : (s.count != null ? ` · ${s.count}` : '');
      if (name) html += `<span class="crisis-theme-tag">${esc(name)}${esc(String(count))}</span>`;
    });
    html += `</div></div>`;
  }

  if (data.hdx_key_figures && data.hdx_key_figures.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Key Figures</div>`;
    html += `<div class="country-card-figures">`;
    data.hdx_key_figures.forEach(f => {
      html += `<div class="country-card-figure"><span class="country-card-figure-value">${esc(String(f.value || ''))}</span><span class="country-card-figure-label">${esc(f.label || '')}</span></div>`;
    });
    html += `</div>`;
    // Active organizations (from HDX operational presence) — shown as chips
    const activeOrgFig = data.hdx_key_figures.find(f => f.orgs && f.orgs.length);
    if (activeOrgFig && activeOrgFig.orgs && activeOrgFig.orgs.length) {
      html += `<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:8px;">`;
      activeOrgFig.orgs.slice(0, 6).forEach(o => {
        html += `<span class="crisis-theme-tag" style="font-size:10px;">${esc(o)}</span>`;
      });
      html += `</div>`;
    }
    html += `</div>`;
  }

  if (gdacs.length) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Active Alerts</div>`;
    gdacs.forEach(a => {
      const alertColor = gdacsColors[a.alert_level];
      html += `<div class="country-card-alert"><span class="country-card-alert-badge" style="background:${alertColor}1a;color:${alertColor};">${esc(a.alert_level || '')}</span> ${esc(a.event_type || '')}: ${esc(a.title || '')}</div>`;
    });
    html += `</div>`;
  }

  if (data.top_themes && data.top_themes.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Themes</div>`;
    html += `<div class="crisis-themes">${data.top_themes.map(t => `<span class="crisis-theme-tag">${esc(t)}</span>`).join('')}</div>`;
    html += `</div>`;
  }

  if (data.recent_reports && data.recent_reports.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Recent Reports</div>`;
    html += `<div class="country-card-reports">`;
    data.recent_reports.slice(0, 5).forEach(r => {
      html += `<div class="country-card-report"><a href="${esc(r.url || '#')}" target="_blank" rel="noopener">${esc(r.title || '')}</a><span class="country-card-report-meta">${esc(r.date || '')} · ${esc(r.source || '')}</span></div>`;
    });
    html += `</div></div>`;
  }

  if (data.worldbank_indicators && Object.keys(data.worldbank_indicators).length > 0) {
    const wbLabels = {
      gdp_per_capita: 'GDP per capita (USD)',
      population: 'Population',
      life_expectancy: 'Life expectancy (years)',
      poverty_rate: 'Poverty rate (%)',
      electricity_access: 'Electricity access (%)',
    };
    html += `<div class="country-card-section"><div class="country-card-section-title">Country Profile</div>`;
    html += `<div class="country-card-figures">`;
    for (const [key, val] of Object.entries(data.worldbank_indicators)) {
      if (val && val.value) {
        const label = wbLabels[key] || key.replace(/_/g, ' ');
        html += `<div class="country-card-figure"><span class="country-card-figure-value">${esc(String(val.value))}</span><span class="country-card-figure-label">${esc(label)} · ${esc(val.year || '')}</span></div>`;
      }
    }
    html += `</div></div>`;
  }

  if (data.sitrep_reports && data.sitrep_reports.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">SITREP Reports</div>`;
    // Pass the country via dataset, never inside an inline onclick JS string —
    // HTML attribute parsing decodes entities before JS runs, so an
    // apostrophe ("Côte d'Ivoire") broke out of the single-quoted literal.
    data.sitrep_reports.forEach(f => {
      html += `<div class="country-card-report"><a href="#" data-action="open-country-sitrep" data-country="${esc(data.country)}">${esc(f)}</a></div>`;
    });
    html += `</div>`;
  }

  // Preview lock — anonymous users see the card but get a register prompt
  if (!isAuthed) {
    html += `<div class="preview-lock-msg"><div class="preview-lock-text">Register to view full report sources and SITREP analysis.</div><button class="preview-lock-btn">Register</button></div>`;
  } else if (data.has_sitrep) {
    html += `<button class="crisis-sitrep-btn" data-action="dash-view-crisis" data-country="${esc(data.country)}">View SITREP →</button>`;
  }

  bodyEl.innerHTML = html;
}

function renderCrisisPanelContent(bodyEl, crisis, isAuthed, color, sevLabels) {
  let html = '';
  html += `<span class="crisis-severity-badge" style="background:${color}1a;color:${color};border:1px solid ${color}44">${sevLabels[crisis.severity] || ''} ATTENTION</span>`;
  if (crisis.headline) html += `<div class="crisis-headline">${esc(crisis.headline)}</div>`;
  if (crisis.summary || crisis.narrative) html += `<div class="crisis-summary">${esc(crisis.summary || crisis.narrative)}</div>`;
  html += `<div class="crisis-meta">`;
  if (crisis.report_count) html += `<span class="crisis-meta-item"><strong>${crisis.report_count}</strong> reports</span>`;
  // Show last updated date
  const lastUpdated = crisis.last_updated || (crisis.date_range && crisis.date_range.max_date) || '';
  if (lastUpdated) {
    const dateStr = lastUpdated.length > 10 ? lastUpdated.substring(0, 10) : lastUpdated;
    html += `<span class="crisis-meta-item" style="color:var(--text-muted);">Updated ${esc(dateStr)}</span>`;
  }
  html += `</div>`;
  if (mapIndicatorLayer && mapIndicatorData) {
    const ind = getCountryIndicatorEntry(crisis);
    const label = mapIndicatorData.label || mapIndicatorLayer;
    html += `<div class="country-card-section"><div class="country-card-section-title">${esc(label)}</div>`;
    if (ind && ind.status === 'observed') {
      const formatted = Number(ind.value).toLocaleString('en-US');
      html += `<div class="crisis-meta"><span class="crisis-meta-item"><strong>${esc(formatted)}</strong> ${esc(ind.unit || '')}</span>`;
      html += `<span class="crisis-meta-item">${esc(ind.source || '')} · ${esc(ind.tier || '')} · as of ${esc(ind.as_of_date || '')}</span></div>`;
    } else {
      html += `<div class="crisis-meta"><span class="crisis-meta-item" style="color:var(--text-muted);">No observation stored (not zero)</span></div>`;
    }
    html += `</div>`;
  }
  if (crisis.live_hazards && crisis.live_hazards.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Live Hazard &amp; Climate Signals (Telemetry)</div>`;
    html += `<div class="country-card-reports">`;
    crisis.live_hazards.slice(0, 4).forEach(h => {
      const src = String(h.source || '').toUpperCase();
      const sev = String(h.severity || '');
      const link = h.url
        ? `<a href="${esc(h.url)}" target="_blank" rel="noopener">${esc(h.title || '')}</a>`
        : `<span>${esc(h.title || '')}</span>`;
      html += `<div class="country-card-report">${link}<span class="country-card-report-meta">${esc(src)} · ${esc(sev)} · ${esc(h.event_date || '')} · awaiting field verification</span></div>`;
    });
    html += `</div></div>`;
  }
  if (crisis.themes && crisis.themes.length) {
    html += `<div class="crisis-themes">${crisis.themes.map(t => `<span class="crisis-theme-tag">${esc(t)}</span>`).join('')}</div>`;
  } else if (crisis.top_themes && crisis.top_themes.length) {
    html += `<div class="crisis-themes">${crisis.top_themes.map(t => `<span class="crisis-theme-tag">${esc(t)}</span>`).join('')}</div>`;
  }
  // Reporting Organizations (from map data, DB-driven)
  if (crisis.top_sources && crisis.top_sources.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Reporting Organizations</div>`;
    html += `<div class="country-card-sources">`;
    crisis.top_sources.slice(0, 5).forEach(s => {
      const name = (typeof s === 'string') ? s : (s.name || '');
      const count = (typeof s === 'string') ? '' : (s.count != null ? ` · ${s.count}` : '');
      if (name) html += `<span class="crisis-theme-tag">${esc(name)}${esc(String(count))}</span>`;
    });
    html += `</div></div>`;
  }
  // Show recent reports (from map data)
  if (crisis.recent_reports && crisis.recent_reports.length > 0) {
    html += `<div class="country-card-section"><div class="country-card-section-title">Latest Reports</div>`;
    html += `<div class="country-card-reports">`;
    crisis.recent_reports.slice(0, 3).forEach(r => {
      html += `<div class="country-card-report"><a href="${esc(r.url || '#')}" target="_blank" rel="noopener">${esc(r.title || '')}</a><span class="country-card-report-meta">${esc(r.date || '')} · ${esc(r.source || '')}</span></div>`;
    });
    html += `</div></div>`;
  }
  if (!isAuthed) {
    html += `<div class="preview-lock-msg"><div class="preview-lock-text">Register to view report sources and full SITREP analysis.</div><button class="preview-lock-btn">Register</button></div>`;
  } else if (crisis.has_sitrep) {
    html += `<button class="crisis-sitrep-btn" data-action="dash-view-crisis" data-country="${esc(crisis.country)}">View SITREP →</button>`;
  }
  bodyEl.innerHTML = html;
}

function closeCrisisPanel() {
  const panel = document.getElementById('dash-crisis-panel');
  if (panel) panel.classList.remove('open');
  // No panel-open class to remove — map stays full-screen
}
