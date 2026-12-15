import React, { useState, useCallback, useMemo } from 'react'
import { createPortal } from 'react-dom'
import { useFilters } from '../state/FilterContext'
import { apiFetch } from '../api/client'
import { cascadeMultiUrl, cascadeUrl, filtersResolveUrl } from '../api/endpoints'
import FilterControl from './FilterControl'
import PageBadge from './PageBadge'
import ExportPdfButton from './ExportPdfButton'

/**
 * FilterBar
 *
 * Renders one dropdown per active page filter + Apply button.
 *
 * Supports multi-directional filter dependencies via the filter_dependencies
 * graph from the page config.  When a filter changes, all targets in the
 * dependency graph are refreshed.  Infinite loops are prevented by a
 * "visited set" pattern — each cascade wave tracks which filter IDs have
 * already been processed and skips them on revisit.
 *
 * Falls back to legacy depends_on_field_name cascade when no
 * filter_dependencies are configured.
 */
// Auto-select-ALL cap: when a resets_target cascade would select every option
// of a multiselect as one CSV value, anything longer than this resets to ''
// ("All") instead. Keeps URLs/permalinks sane when an unconstrained target has
// hundreds of options (e.g. 635 plan IDs ≈ 4.7KB CSV). Server twin:
// AUTO_SELECT_ALL_MAX_CHARS in posterra_portal/controllers/widget_api.py —
// keep the two values in sync.
const AUTO_SELECT_ALL_MAX_CHARS = 1500

export default function FilterBar({ headerBadges = [] }) {
  const {
    config, pendingValues, setPendingFilter, applyFilters, applyImmediate,
    crossFilterResolverRef,
    accessToken, refreshToken, apiBase,
    currentTabKey,
  } = useFilters()
  const { filters = [], filter_dependencies = [] } = config

  // Dynamic options for cascaded filters (filter.id → [{value, label}])
  const [dynamicOptions, setDynamicOptions] = useState({})

  // ── Build dependency graph lookup maps ──────────────────────────────────
  const { sourceToTargets, targetToSources, filtersById, useNewDeps } = useMemo(() => {
    const s2t = new Map()  // sourceId → [{targetId, targetParam, propagation, resets_target}]
    const t2s = new Map()  // targetId → [{sourceId, sourceParam}]
    const byId = new Map()

    for (const f of filters) {
      byId.set(f.id, f)
    }

    const hasNewDeps = filter_dependencies.length > 0

    for (const dep of filter_dependencies) {
      // sourceToTargets — resolve targetParam with fallback to filter's param_name
      const tgtFilter = byId.get(dep.target_filter_id)
      if (!s2t.has(dep.source_filter_id)) s2t.set(dep.source_filter_id, [])
      s2t.get(dep.source_filter_id).push({
        targetId: dep.target_filter_id,
        targetParam: dep.target_param
          || (tgtFilter && (tgtFilter.param_name || tgtFilter.field_name))
          || '',
        propagation: dep.propagation,
        resets_target: dep.resets_target,
      })
      // targetToSources — resolve sourceParam with fallback to filter's param_name
      if (!t2s.has(dep.target_filter_id)) t2s.set(dep.target_filter_id, [])
      const srcFilter = byId.get(dep.source_filter_id)
      t2s.get(dep.target_filter_id).push({
        sourceId: dep.source_filter_id,
        sourceParam: dep.source_param
          || (srcFilter && (srcFilter.param_name || srcFilter.field_name))
          || '',
      })
    }

    return { sourceToTargets: s2t, targetToSources: t2s, filtersById: byId, useNewDeps: hasNewDeps }
  }, [filters, filter_dependencies])

  // ── Pending values ref for reading latest values during async cascade ──
  // We use a ref to avoid stale closures in the recursive cascade.
  const pendingRef = React.useRef(pendingValues)
  pendingRef.current = pendingValues

  // ── Legacy: recursively reset all descendant filters ───────────────────
  const resetDescendantsLegacy = useCallback((parentParamName) => {
    const descendants = filters.filter(f =>
      f.depends_on_field_name === parentParamName
    )
    for (const desc of descendants) {
      const descParam = desc.param_name || desc.field_name
      setPendingFilter(descParam, '')
      setDynamicOptions(prev => ({ ...prev, [desc.id]: [] }))
      resetDescendantsLegacy(descParam)
    }
  }, [filters, setPendingFilter])

  // ── Legacy cascade handler ─────────────────────────────────────────────
  const handleLegacyCascade = useCallback(async (filter, newValue) => {
    const paramKey = filter.param_name || filter.field_name
    setPendingFilter(paramKey, newValue)

    const childFilters = filters.filter(f => f.depends_on_field_name === paramKey)
    for (const child of childFilters) {
      const childParam = child.param_name || child.field_name
      try {
        const url = cascadeUrl(apiBase, child.id, newValue)
        const data = await apiFetch(url, accessToken, {}, refreshToken)
        setDynamicOptions(prev => ({ ...prev, [child.id]: data.options || [] }))
        setPendingFilter(childParam, '')
        resetDescendantsLegacy(childParam)
      } catch (err) {
        console.warn('Cascade fetch failed for filter', child.id, err)
      }
    }
  }, [filters, setPendingFilter, apiBase, accessToken, refreshToken, resetDescendantsLegacy])

  // ── New graph-based cascade handler ────────────────────────────────────
  // Uses a mutable `valuesSnapshot` to track all values set during this
  // cascade wave.  This avoids reading stale React state (setPendingFilter
  // is async) when building constraints for deeply nested cascades.
  //
  // Two-phase processing: first fetch options for ALL direct targets of the
  // source filter, THEN recurse into each target's children.  This prevents
  // a recursive branch from consuming visited-set slots before sibling
  // targets (including reverse/bidirectional edges) are processed.
  const handleGraphCascade = useCallback(async (filter, newValue, visitedSet, valuesSnapshot) => {
    const visited = visitedSet || new Set()
    // On first call, snapshot current pending values; on recursion, reuse.
    const snapshot = valuesSnapshot || { ...pendingRef.current }
    const isRoot = !visitedSet

    visited.add(filter.id)

    const paramKey = filter.param_name || filter.field_name
    setPendingFilter(paramKey, newValue)
    snapshot[paramKey] = newValue  // keep snapshot in sync

    const targets = sourceToTargets.get(filter.id) || []

    // Pre-clear ALL reachable filters with resets_target=True, not just
    // direct targets.  In bidirectional/cyclic graphs, a filter reachable
    // through a chain of edges would otherwise contribute stale constraint
    // values (e.g., switching from a CA to TX provider would still see
    // County=LA and City=Burbank when refreshing State's options).
    // This walk runs ONLY on the root call — recursive calls reuse the
    // already-cleared snapshot.
    if (isRoot) {
      const toReset = new Set()
      const seen = new Set([filter.id])
      const stack = [filter.id]
      while (stack.length > 0) {
        const nodeId = stack.pop()
        const edges = sourceToTargets.get(nodeId) || []
        for (const edge of edges) {
          if (seen.has(edge.targetId)) continue
          seen.add(edge.targetId)
          if (edge.resets_target) toReset.add(edge.targetId)
          stack.push(edge.targetId)  // keep walking even if this edge doesn't reset
        }
      }
      for (const resetId of toReset) {
        const tf = filtersById.get(resetId)
        if (tf) {
          const tp = tf.param_name || tf.field_name
          if (tp && snapshot[tp]) {
            console.debug(`[CASCADE]   pre-clear reachable target: ${tp} (was "${snapshot[tp]}")`)
            snapshot[tp] = ''
          }
        }
      }
    }

    if (isRoot) {
      console.debug(`[CASCADE] ▶ START: filter=${filter.name}(id=${filter.id}, param=${paramKey}), value="${newValue}", targets=${targets.length}`)
      console.debug(`[CASCADE]   snapshot:`, { ...snapshot })
    }

    // ── Phase 1: Process all direct targets (fetch options, handle resets) ──
    const processedTargets = []  // [{targetFilter, edge, targetParam}]

    for (const edge of targets) {
      if (visited.has(edge.targetId)) {
        console.debug(`[CASCADE]   ⏭ SKIP target=${edge.targetId} (already visited)`)
        continue  // cycle prevention
      }

      const targetFilter = filtersById.get(edge.targetId)
      if (!targetFilter) {
        console.debug(`[CASCADE]   ⚠ target=${edge.targetId} not found in filtersById`)
        continue
      }

      const targetParam = edge.targetParam || targetFilter.param_name || targetFilter.field_name

      // propagation=optional: skip if target already has an explicit user selection
      if (edge.propagation === 'optional' && snapshot[targetParam] && snapshot[targetParam] !== 'all') {
        console.debug(`[CASCADE]   ⏭ SKIP target=${targetFilter.name} (propagation=optional, has value="${snapshot[targetParam]}")`)
        continue
      }

      visited.add(edge.targetId)

      // Build constraint dict from ALL sources of this target,
      // reading values from the snapshot (not stale React state).
      const sources = targetToSources.get(edge.targetId) || []
      const constraints = {}
      for (const src of sources) {
        // Resolve source param with fallback to the filter's own param_name
        const srcParam = src.sourceParam
          || (filtersById.get(src.sourceId) || {}).param_name
          || (filtersById.get(src.sourceId) || {}).field_name
          || ''
        const val = srcParam ? (snapshot[srcParam] || '') : ''
        if (val && val !== 'all') {
          constraints[src.sourceId] = val
        }
      }

      // Build allValues from snapshot (param_name → value) for full-state scoping
      const allValues = {}
      for (const [p, v] of Object.entries(snapshot)) {
        if (v && v !== 'all') {
          allValues[p] = v
        }
      }

      console.debug(`[CASCADE]   → target=${targetFilter.name}(id=${edge.targetId}), constraints=`, constraints, `, resets=${edge.resets_target}, propagation=${edge.propagation}`)

      // Fetch new options for this target
      let opts = []
      try {
        const url = cascadeMultiUrl(apiBase, edge.targetId, constraints, allValues)
        console.debug(`[CASCADE]     GET ${url}`)
        const data = await apiFetch(url, accessToken, {}, refreshToken)
        opts = data.options || []
        console.debug(`[CASCADE]     ✓ ${opts.length} options returned for target=${targetFilter.name}`)
        setDynamicOptions(prev => ({ ...prev, [edge.targetId]: opts }))
      } catch (err) {
        console.warn('[CASCADE]     ✗ Cascade/multi fetch FAILED for filter', edge.targetId, err)
      }

      // Handle target value based on resets_target
      if (edge.resets_target) {
        let autoVal = ''
        if (opts.length === 1 && !targetFilter.include_all_option) {
          // Exactly 1 option, no "All" → auto-select it
          autoVal = opts[0].value
        } else if (
          targetFilter.is_multiselect &&
          opts.length > 1 &&
          !targetFilter.include_all_option
        ) {
          // Multi-select with 2+ real options, no "All" → select ALL as CSV.
          // Capped: a giant all-options CSV (e.g. 635 plan IDs) resets to ''
          // instead — same "All" semantics, sane URLs.
          autoVal = opts.map(o => o.value).filter(Boolean).join(',')
          if (autoVal.length > AUTO_SELECT_ALL_MAX_CHARS) autoVal = ''
        }
        // else: 0 options or has include_all_option → reset to '' (user chooses)
        setPendingFilter(targetParam, autoVal)
        snapshot[targetParam] = autoVal
      } else {
        // Keep current value, but remove it if no longer in refreshed options
        const currentVal = snapshot[targetParam] || ''
        if (currentVal && opts.length > 0) {
          if (targetFilter.is_multiselect && currentVal.includes(',')) {
            // Multi-select: prune individual CSV values not in new options
            const validValues = new Set(opts.map(o => o.value))
            const kept = currentVal.split(',').filter(v => validValues.has(v.trim()))
            const prunedVal = kept.join(',')
            if (prunedVal !== currentVal) {
              setPendingFilter(targetParam, prunedVal)
              snapshot[targetParam] = prunedVal
            }
          } else {
            // Single-select: clear if value not in new options
            const stillValid = opts.some(o => o.value === currentVal)
            if (!stillValid) {
              setPendingFilter(targetParam, '')
              snapshot[targetParam] = ''
            }
          }
        }
      }

      processedTargets.push({ targetFilter, edge, targetParam })
    }

    // ── Phase 2: Recurse into each processed target's children ─────────────
    for (const { targetFilter, edge, targetParam } of processedTargets) {
      const targetCurrentValue = snapshot[targetParam] || ''
      await handleGraphCascade(targetFilter, targetCurrentValue, visited, snapshot)
    }

    if (isRoot) {
      console.debug(`[CASCADE] ◼ END: filter=${filter.name}`)
    }
  }, [sourceToTargets, targetToSources, filtersById, setPendingFilter, apiBase, accessToken, refreshToken])

  // ── Batch cascade handler (single HTTP call) ─────────────────────────
  const handleBatchCascade = useCallback(async (filter, newValue) => {
    const paramKey = filter.param_name || filter.field_name
    setPendingFilter(paramKey, newValue)

    const pageId = config.page?.id
    if (!pageId) {
      console.warn('[CASCADE-BATCH] No page_id in config, falling back to graph cascade')
      await handleGraphCascade(filter, newValue, null, null)
      return
    }

    // Build current_values from pending state
    const currentValues = { ...pendingRef.current, [paramKey]: newValue }

    console.debug(`[CASCADE-BATCH] ▶ START: filter=${filter.name}(id=${filter.id}), value="${newValue}"`)

    try {
      const url = filtersResolveUrl(apiBase)
      const data = await apiFetch(url, accessToken, {
        method: 'POST',
        body: JSON.stringify({
          page_id: pageId,
          changed_filter_id: filter.id,
          changed_value: newValue,
          current_values: currentValues,
        }),
      }, refreshToken)

      const updated = data.updated_filters || {}
      const filterCount = Object.keys(updated).length
      console.debug(`[CASCADE-BATCH] ✓ ${filterCount} filters updated`)

      // Apply all updates in one sweep
      for (const [filterId, info] of Object.entries(updated)) {
        // Update options
        setDynamicOptions(prev => ({
          ...prev,
          [parseInt(filterId, 10)]: info.options || [],
        }))
        // Update value if changed
        if (info.value_changed) {
          setPendingFilter(info.param_name, info.new_value)
        }
      }

      console.debug(`[CASCADE-BATCH] ◼ END: filter=${filter.name}`)
    } catch (err) {
      console.warn('[CASCADE-BATCH] ✗ Batch resolve failed, falling back to graph cascade:', err)
      // Graceful fallback to the per-target cascade
      await handleGraphCascade(filter, newValue, null, null)
    }
  }, [config, setPendingFilter, apiBase, accessToken, refreshToken, handleGraphCascade])

  // ── Unified handler: picks batch → graph → legacy path ────────────────
  const handleFilterChange = useCallback(async (filter, newValue) => {
    if (useNewDeps) {
      await handleBatchCascade(filter, newValue)
    } else {
      await handleLegacyCascade(filter, newValue)
    }
  }, [useNewDeps, handleBatchCascade, handleLegacyCascade])

  // ── Cross-filter (map click) cascade resolver ──────────────────────────
  // applyCrossFilter (in-widget cross-filter clicks, e.g. choropleth regions)
  // changes filter VALUES without going through handleFilterChange, so
  // dependent dropdowns would keep stale options (County stuck on the
  // previous state's list). FilterContext calls the resolver registered
  // below BEFORE committing filterValues: these helpers refresh dependent
  // options and RETURN the cascade's value resets, so the click patch and
  // the resets land as ONE filterValues commit → ONE widget refetch wave.
  // baseValues = pending values + the click patch (passed explicitly:
  // pendingRef is stale here because the resolver runs before React
  // re-renders from applyCrossFilter's setPendingValues).

  // Fallback mirror of handleGraphCascade: run it on a private snapshot and
  // return whatever the cascade changed vs the pre-cascade values.
  const crossFilterGraphCascade = useCallback(async (filter, newValue, baseValues) => {
    const paramKey = filter.param_name || filter.field_name
    const before = { ...baseValues, [paramKey]: newValue }
    const snapshot = { ...before }
    await handleGraphCascade(filter, newValue, null, snapshot)
    const valuePatch = {}
    for (const [k, v] of Object.entries(snapshot)) {
      if ((before[k] ?? '') !== (v ?? '')) valuePatch[k] = v
    }
    return valuePatch
  }, [handleGraphCascade])

  // Mirror of handleBatchCascade (single HTTP call) that returns the resets.
  const crossFilterBatchCascade = useCallback(async (filter, newValue, baseValues) => {
    const paramKey = filter.param_name || filter.field_name
    const pageId = config.page?.id
    if (!pageId) {
      return crossFilterGraphCascade(filter, newValue, baseValues)
    }
    const currentValues = { ...baseValues, [paramKey]: newValue }
    console.debug(`[CASCADE-XFILTER] ▶ START: filter=${filter.name}(id=${filter.id}), value="${newValue}"`)
    try {
      const url = filtersResolveUrl(apiBase)
      const data = await apiFetch(url, accessToken, {
        method: 'POST',
        body: JSON.stringify({
          page_id: pageId,
          changed_filter_id: filter.id,
          changed_value: newValue,
          current_values: currentValues,
        }),
      }, refreshToken)

      const updated = data.updated_filters || {}
      const valuePatch = {}
      for (const [filterId, info] of Object.entries(updated)) {
        setDynamicOptions(prev => ({
          ...prev,
          [parseInt(filterId, 10)]: info.options || [],
        }))
        if (info.value_changed && info.param_name) {
          valuePatch[info.param_name] = info.new_value
        }
      }
      console.debug(`[CASCADE-XFILTER] ◼ END: ${Object.keys(updated).length} filters updated`)
      return valuePatch
    } catch (err) {
      console.warn('[CASCADE-XFILTER] ✗ Batch resolve failed, falling back to graph cascade:', err)
      return crossFilterGraphCascade(filter, newValue, baseValues)
    }
  }, [config, apiBase, accessToken, refreshToken, crossFilterGraphCascade])

  // Legacy mirror of handleLegacyCascade (pages with depends_on_field_name
  // and no dependency edges): refresh child options, return child +
  // descendant resets.
  const crossFilterLegacyCascade = useCallback(async (filter, newValue, baseValues) => {
    const paramKey = filter.param_name || filter.field_name
    const valuePatch = {}
    const collectDescendantResets = (parentParam) => {
      for (const desc of filters.filter(f => f.depends_on_field_name === parentParam)) {
        const dp = desc.param_name || desc.field_name
        if (!dp) continue
        valuePatch[dp] = ''
        setDynamicOptions(prev => ({ ...prev, [desc.id]: [] }))
        collectDescendantResets(dp)
      }
    }
    const children = filters.filter(f => f.depends_on_field_name === paramKey)
    for (const child of children) {
      const childParam = child.param_name || child.field_name
      try {
        const url = cascadeUrl(apiBase, child.id, newValue)
        const data = await apiFetch(url, accessToken, {}, refreshToken)
        setDynamicOptions(prev => ({ ...prev, [child.id]: data.options || [] }))
        if (childParam) {
          valuePatch[childParam] = ''
          collectDescendantResets(childParam)
        }
      } catch (err) {
        console.warn('[CASCADE-XFILTER] Legacy cascade fetch failed for filter', child.id, err)
      }
    }
    const changed = {}
    for (const [k, v] of Object.entries(valuePatch)) {
      if ((baseValues[k] ?? '') !== v) changed[k] = v
    }
    return changed
  }, [filters, apiBase, accessToken, refreshToken])

  // Resolver: cascade each patched filter that has dependents and merge the
  // resulting value resets. Filters nothing depends on resolve to {} with no
  // API call. Registered with FilterContext so applyCrossFilter can await it.
  const resolveCrossFilterPatch = useCallback(async (patch, baseOverride) => {
    const valuePatch = {}
    for (const [param, value] of Object.entries(patch || {})) {
      const filter = filters.find(f => (f.param_name || f.field_name) === param)
      if (!filter) continue
      const hasNewTargets = useNewDeps && (sourceToTargets.get(filter.id) || []).length > 0
      const hasLegacyChildren = !useNewDeps && filters.some(f => f.depends_on_field_name === param)
      if (!hasNewTargets && !hasLegacyChildren) continue
      // Immediate-apply passes the APPLIED base; cross-filter clicks pass none
      // → the pending snapshot (existing behavior, unchanged).
      const base = { ...(baseOverride || pendingRef.current), ...patch, ...valuePatch }
      const resets = useNewDeps
        ? await crossFilterBatchCascade(filter, value, base)
        : await crossFilterLegacyCascade(filter, value, base)
      Object.assign(valuePatch, resets)
    }
    return valuePatch
  }, [filters, useNewDeps, sourceToTargets, crossFilterBatchCascade, crossFilterLegacyCascade])

  React.useEffect(() => {
    if (!crossFilterResolverRef) return undefined
    crossFilterResolverRef.current = resolveCrossFilterPatch
    return () => { crossFilterResolverRef.current = null }
  }, [crossFilterResolverRef, resolveCrossFilterPatch])

  // ── Clear All handler ──────────────────────────────────────────────
  const handleClearAll = useCallback(() => {
    filters
      .filter(f => f.is_visible !== false)
      .forEach(f => {
        const key = f.param_name || f.field_name
        if (!key) return
        // hide_all single-select filters have no empty "All" choice — reset to
        // the server default (e.g. latest month) instead of leaving them blank.
        if (f.hide_all_option && !f.is_multiselect && f.default_value) {
          setPendingFilter(key, f.default_value)
        } else {
          setPendingFilter(key, '')
        }
      })
    // Reset dynamic options so dropdowns fall back to the original
    // unfiltered server options (filter.options from page load).
    setDynamicOptions({})
  }, [filters, setPendingFilter])

  // ── Placement split (D1) ───────────────────────────────────────────────
  // Filter Bar filters render in the bar; page_header_* filters portal into
  // the QWeb header slots alongside badges (unified renderer below).
  const regionOf = f => f.display_region || 'filter_bar'
  const visibleFilters = filters.filter(f => f.is_visible !== false)
  const barFilters = visibleFilters.filter(f => regionOf(f) === 'filter_bar')
  const headerFilters = visibleFilters.filter(
    f => regionOf(f) === 'page_header_start' || regionOf(f) === 'page_header_end')
  // Phase T: tab-scoped filters — the ACTIVE tab's only. Filters of other
  // tabs stay mounted in state/URL (scoping is at SQL application, server
  // side) but render nothing until their tab is opened. This is a PORTAL
  // out of the ONE FilterBar instance — never a second FilterBar mount
  // (it owns cascade state; two mounts = two controllers).
  const tabFilters = visibleFilters.filter(
    f => regionOf(f) === 'tab_filter_bar' && f.tab_key
      && f.tab_key === currentTabKey)

  // Per-filter change: an 'immediate' filter applies at once from the APPLIED
  // base (one commit); a 'manual' filter sets pending + cascades and waits for
  // an Apply button. Both cascade dependent options identically.
  const onChangeFor = (filter) => (val) => {
    const key = filter.param_name || filter.field_name
    if (filter.apply_behavior === 'immediate') {
      applyImmediate({ [key]: val })
    } else {
      handleFilterChange(filter, val)
    }
  }

  const renderControl = (filter) => {
    const options = dynamicOptions[filter.id] ?? filter.options ?? []
    const key = filter.param_name || filter.field_name
    return (
      <FilterControl
        filter={filter}
        options={options}
        value={pendingValues[key] || ''}
        onChange={onChangeFor(filter)}
      />
    )
  }

  // ── Filter bar (only filter_bar filters) ───────────────────────────────
  // Apply / Clear All: always shown UNLESS the page opts in
  // (page.hide_filter_bar_buttons → config key present only when on) AND every
  // bar filter is 'immediate' — such a bar applies on every change, so the
  // buttons do nothing. A manual bar filter keeps them, so it can be applied.
  // Pages without the option are unchanged.
  const barHasManual = barFilters.some(f => f.apply_behavior !== 'immediate')
  const barShowsApply = !config.hide_filter_bar_buttons || barHasManual
  const bar = barFilters.length > 0 ? (
    <div className="pv-ctx-filter-bar">
      {barFilters.map(filter => {
        const key = filter.param_name || filter.field_name
        return (
          <div key={filter.id} className="pv-ctx-filter-group">
            <label className="pv-ctx-filter-label" htmlFor={`ctx-${key}-select`}>
              {filter.name}
            </label>
            {renderControl(filter)}
          </div>
        )
      })}
      {barShowsApply && (
        <div className="pv-ctx-filter-group pv-ctx-apply-group">
          <button type="button" className="btn btn-primary pv-ctx-apply-btn"
                  id="ctx-apply-btn" onClick={applyFilters}>Apply</button>
          <button type="button" className="btn btn-outline-secondary pv-ctx-clear-btn"
                  id="ctx-clear-btn" onClick={handleClearAll}>Clear All</button>
        </div>
      )}
    </div>
  ) : null

  // ── Unified header renderer (filters + badges, one owner) ───────────────
  // Merges header filters + page-header badges into typed items and sorts each
  // slot by (sequence, type, id) so placement is deterministic. Badge-only
  // pages still render their badges (this replaces the old <HeaderActions>).
  const buildSlotItems = (slotRegion, withApply) => {
    const items = []
    for (const f of headerFilters) {
      if (regionOf(f) === slotRegion) {
        items.push({ type: 'filter', seq: f.sequence || 0, id: f.id, filter: f })
      }
    }
    for (const b of (headerBadges || [])) {
      if (b.placement === slotRegion) {
        items.push({ type: 'badge', seq: b.sequence || 0, id: b.id, badge: b })
      }
    }
    items.sort((a, b) =>
      (a.seq - b.seq)
      || (a.type < b.type ? -1 : a.type > b.type ? 1 : 0)
      || (a.id - b.id))
    const nodes = items.map(i => (
      i.type === 'filter'
        ? <div key={`f${i.id}`} className="pv-header-filter" title={i.filter.name}>{renderControl(i.filter)}</div>
        : <PageBadge key={`b${i.id}`} badge={i.badge} />
    ))
    if (withApply) {
      nodes.push(
        <div key="hdr-apply" className="pv-header-apply">
          <button type="button" className="btn btn-sm btn-primary" onClick={applyFilters}>Apply</button>
          <button type="button" className="btn btn-sm btn-outline-secondary" onClick={handleClearAll}>Clear All</button>
        </div>
      )
    }
    return nodes
  }

  // ── Tab filter slot (Phase T) ───────────────────────────────────────────
  // Same pending/apply/cascade engine as the bar; only PLACEMENT differs.
  // Apply renders here only when a manual tab filter exists AND the main
  // bar shows no Apply of its own — the "Apply renders EXACTLY ONCE" principle.
  const tabHasManual = tabFilters.some(f => f.apply_behavior !== 'immediate')
  const tabItems = tabFilters.length > 0 ? (
    <div className="pv-tab-ctx-filter-bar">
      {tabFilters.map(filter => {
        const key = filter.param_name || filter.field_name
        return (
          <div key={filter.id} className="pv-ctx-filter-group">
            <label className="pv-ctx-filter-label" htmlFor={`ctx-${key}-select`}>
              {filter.name}
            </label>
            {renderControl(filter)}
          </div>
        )
      })}
      {tabHasManual && !(bar && barShowsApply) && (
        <div className="pv-ctx-filter-group pv-ctx-apply-group">
          <button type="button" className="btn btn-sm btn-primary"
                  onClick={applyFilters}>Apply</button>
          <button type="button" className="btn btn-sm btn-outline-secondary"
                  onClick={handleClearAll}>Clear All</button>
        </div>
      )}
    </div>
  ) : null
  const tabSlotEl = typeof document !== 'undefined' && document.getElementById('pv-tab-filter-bar')

  const startEl = typeof document !== 'undefined' && document.getElementById('pv-page-header-actions-start')
  const endEl = typeof document !== 'undefined' && document.getElementById('pv-page-header-actions-end')
  // Badge strip under the subtitle — badges only (filters never target it),
  // so it carries no Apply button.
  const stripEl = typeof document !== 'undefined' && document.getElementById('pv-page-header-strip')
  const stripItems = buildSlotItems('page_header_strip', false)
  // Manual header filters need an Apply trigger (the bar may be hidden). Render
  // it EXACTLY ONCE — in the slot that holds header filters (end preferred) —
  // never once per slot. Clear All is global, matching the bar's Clear All.
  const headerHasManual = headerFilters.some(f => f.apply_behavior !== 'immediate')
  const endHasFilter = headerFilters.some(f => regionOf(f) === 'page_header_end')
  const applySlot = headerHasManual ? (endHasFilter ? 'page_header_end' : 'page_header_start') : null
  const startItems = buildSlotItems('page_header_start', applySlot === 'page_header_start')
  const endItems = buildSlotItems('page_header_end', applySlot === 'page_header_end')
  // Export PDF renders EXACTLY ONCE, last in the END slot (the server opens
  // that slot for every PDF-enabled page, even without end badges/filters),
  // and only on the tabs the admin selected (same rule the server enforces).
  const pdf = config.pdf_export
  const pdfOnThisTab = !!pdf?.enabled && (
    !pdf.tab_restricted
    || !(config.tabs || []).length
    || (pdf.tab_keys || []).includes(currentTabKey)
  )
  if (pdfOnThisTab) {
    endItems.push(<ExportPdfButton key="hdr-pdf-export" />)
  }

  if (!bar && !tabItems && startItems.length === 0 && endItems.length === 0 && stripItems.length === 0) return null

  return (
    <>
      {bar}
      {startEl && startItems.length > 0 && createPortal(startItems, startEl)}
      {endEl && endItems.length > 0 && createPortal(endItems, endEl)}
      {stripEl && stripItems.length > 0 && createPortal(stripItems, stripEl)}
      {tabSlotEl && tabItems && createPortal(tabItems, tabSlotEl)}
    </>
  )
}
