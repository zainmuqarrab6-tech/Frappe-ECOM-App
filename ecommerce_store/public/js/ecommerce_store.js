// Copyright (c) 2026, Zain and contributors
// Shopify-style Left Sidebar Hierarchy and Clean Navigation

(function () {
	let isNestingSubmenu = false;
	let isPinningSettings = false;

	const SUB_ITEMS = [
		{ name: "Collections", route: "product-category" },
		{ name: "Inventory", route: "stock-adjustment" },
		{ name: "Purchase orders", route: "store-purchase-order" },
		{ name: "Transfers", route: "store-inventory-transfer" },
		{ name: "Gift cards", route: "store-gift-card" }
	];

	function findSidebarItem(label) {
		let $el = $(`.body-sidebar .sidebar-items .sidebar-item-container[item-name="${label}"]`);
		if ($el.length) return $el;
		$el = $(`.body-sidebar .sidebar-items .sidebar-item-container[data-id="${label}"]`);
		if ($el.length) return $el;
		$el = $(`.body-sidebar .body-sidebar-bottom .sidebar-item-container[item-name="${label}"]`);
		if ($el.length) return $el;
		$(`.body-sidebar .sidebar-item-container`).each(function () {
			if ($(this).find(".sidebar-item-label").first().text().trim() === label) {
				$el = $(this);
				return false;
			}
		});
		return $el;
	}

	function removeDockSettings() {
		const $dock = $("#desk-dock, .dock");
		if (!$dock.length) return;

		$dock.find(".dock-item-settings-bottom").remove();

		$dock.find(".dock-item, button, a").each(function () {
			const $btn = $(this);
			if ($btn.hasClass("dock-user-button") || $btn.closest(".dock-user").length) return;
			if ($btn.closest(".dock-logo").length) return;

			const label = (
				$btn.attr("aria-label") ||
				$btn.attr("title") ||
				$btn.attr("data-id") ||
				$btn.attr("data-name") ||
				$btn.text() ||
				""
			).trim().toLowerCase();

			if (label.includes("setting")) {
				$btn.remove();
				return;
			}

			if (
				$btn.find("svg.icon-settings, [data-icon*='setting'], [item-icon*='setting']").length ||
				$btn.find("use[href*='setting'], svg [href*='setting']").length ||
				$btn.find("svg path[d*='19.4 15']").length
			) {
				$btn.remove();
			}
		});
	}

	function setupShopifyProductSubmenu() {
		if (isNestingSubmenu) return;
		const $sidebar = $(".body-sidebar .sidebar-items");
		if (!$sidebar.length) return;

		const $productItem = findSidebarItem("Products");
		if (!$productItem || !$productItem.length) return;

		isNestingSubmenu = true;

		// 1. Ensure sub-container exists inside Products item
		let $nested = $productItem.find("> .shopify-product-subitems");
		if (!$nested.length) {
			$nested = $('<div class="sidebar-child-item nested-container shopify-product-subitems"></div>');
			$productItem.append($nested);
		}

		// 2. Add chevron toggle button to Products item if not already present
		const $anchor = $productItem.find("> .standard-sidebar-item > .item-anchor");
		if ($anchor.length && !$productItem.find(".shopify-product-chevron").length) {
			const $chevron = $(`
				<button type="button" class="btn-reset shopify-product-chevron" title="Toggle sub-options" aria-label="Toggle sub-options">
					<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
						<polyline points="6 9 12 15 18 9"></polyline>
					</svg>
				</button>
			`);

			$chevron.on("click", function (e) {
				e.preventDefault();
				e.stopPropagation();
				$nested.toggleClass("collapsed");
				$chevron.toggleClass("collapsed");
			});

			$anchor.append($chevron);
		}

		// 3. Move each sub-item physically inside the Products nested container
		SUB_ITEMS.forEach(sub => {
			const $subItem = findSidebarItem(sub.name);
			if ($subItem && $subItem.length && !$nested.has($subItem).length) {
				$nested.append($subItem);
			}
		});

		// 4. Determine current active route state
		const currentPath = (window.location.pathname || "").toLowerCase() + (window.location.hash || "").toLowerCase();
		const currentRoute = (frappe.get_route_str ? frappe.get_route_str() : "").toLowerCase();
		const fullRoute = currentPath + " " + currentRoute;

		const isProductActive = fullRoute.includes("/product") || fullRoute.includes("product");
		let isAnySubActive = false;

		SUB_ITEMS.forEach(sub => {
			const $subItem = $nested.find(`.sidebar-item-container[item-name="${sub.name}"], .sidebar-item-container[data-id="${sub.name}"]`);
			const isThisSubActive = fullRoute.includes(sub.route) || fullRoute.includes(sub.name.toLowerCase().replace(/ /g, "-"));
			if (isThisSubActive) {
				isAnySubActive = true;
				$subItem.addClass("active-subitem");
			} else {
				$subItem.removeClass("active-subitem");
			}
		});

		// Active styling for Products parent pill
		if (isProductActive && !isAnySubActive) {
			$productItem.addClass("shopify-parent-active");
		} else {
			$productItem.removeClass("shopify-parent-active");
		}

		isNestingSubmenu = false;
	}

	function pinSettingsAtEnd() {
		if (isPinningSettings) return;
		isPinningSettings = true;
		try {
			// 1. Proactively remove left dock gear buttons
			removeDockSettings();

			// 2. Locate Settings in sidebar
			let $settingsItem = findSidebarItem("Settings");
			if (!$settingsItem || !$settingsItem.length) {
				$settingsItem = $(".body-sidebar .sidebar-item-container[item-name='Settings']");
			}
			if (!$settingsItem || !$settingsItem.length) {
				$settingsItem = $(".body-sidebar .sidebar-item-container:has([href*='Store%20Settings'], [href*='store-settings'])");
			}

			if ($settingsItem && $settingsItem.length) {
				const $sidebarBottom = $(".body-sidebar .body-sidebar-bottom");
				if ($sidebarBottom.length) {
					// Move to bottom container so it sits at the absolute bottom of the panel
					if (!$sidebarBottom.children(".sidebar-item-container[item-name='Settings']").length) {
						$sidebarBottom.append($settingsItem);
					}
				} else {
					// Fallback: append to the end of sidebar-items
					const $sidebarItems = $(".body-sidebar .sidebar-items");
					if (!$sidebarItems.has($settingsItem).length) {
						$sidebarItems.append($settingsItem);
					}
				}

				$settingsItem.addClass("shopify-pinned-settings");
			}
		} finally {
			isPinningSettings = false;
		}
	}

	function enableDeskFullWidth() {
		try {
			localStorage.container_fullwidth = "true";
			$(document.body).addClass("full-width");
			if (window.frappe && frappe.ui && frappe.ui.toolbar) {
				frappe.ui.toolbar.set_fullwidth_if_enabled();
			}
		} catch (e) {}
	}

	function runAllSidebarEnhancements() {
		enableDeskFullWidth();
		removeDockSettings();
		setupShopifyProductSubmenu();
		pinSettingsAtEnd();
	}

	// -----------------------------------------------------------------
	// Real-time-ish refresh for Desk list views (Orders, Products, etc.)
	// Frappe Desk list views don't auto-refresh when data is created/changed
	// by external API calls (merchant portal/storefront). We:
	// 1) listen to realtime events (best effort)
	// 2) poll-refresh the active list every 8s (reliable fallback)
	// -----------------------------------------------------------------
	const REALTIME_DOCTYPES = new Set([
		"Store Order",
		"Product",
		"Product Category",
		"Store Customer",
		"Store Coupon",
		"Product Review",
		"Store Settings",
		"Store Theme Settings"
	]);

	function getActiveListDoctype() {
		try {
			const route = (window.frappe && frappe.get_route && frappe.get_route()) || [];
			if (route[0] === "List" && route[1]) return decodeURIComponent(route[1]);
			// fallback for older route shapes
			const hash = (window.location.hash || "").replace(/^#/, "");
			if (hash.toLowerCase().startsWith("list/")) {
				const parts = hash.split("/");
				if (parts[1]) return decodeURIComponent(parts[1]);
			}
		} catch (e) {}
		return null;
	}

	function refreshActiveList(doctypeHint) {
		try {
			const active = getActiveListDoctype();
			if (!active || !REALTIME_DOCTYPES.has(active)) return;
			if (doctypeHint && REALTIME_DOCTYPES.has(doctypeHint) && doctypeHint !== active) return;

			// Frappe v16 desk global
			if (window.cur_list && cur_list.doctype === active) {
				if (typeof cur_list.refresh === "function") {
					// Avoid piling up refreshes
					if (cur_list.__ec_refreshing) return;
					cur_list.__ec_refreshing = true;
					Promise.resolve(cur_list.refresh())
						.catch(() => {})
						.finally(() => { cur_list.__ec_refreshing = false; });
					return;
				}
			}

			// Generic fallback
			if (frappe.get_list_view) {
				const lv = frappe.get_list_view(active);
				if (lv && typeof lv.refresh === "function") lv.refresh();
			}
		} catch (e) {
			// never break desk UI
		}
	}

	let listPollTimer = null;
	function startListAutoRefresh() {
		if (listPollTimer) return;
		listPollTimer = setInterval(function () {
			if (document.visibilityState !== "visible") return;
			refreshActiveList();
		}, 4000);
	}

	function isEcommerceWorkspace() {
		try {
			const route = (frappe.get_route && frappe.get_route()) || [];
			const page = (route[0] || "").toString().toLowerCase();
			const name = (route[1] || "").toString().toLowerCase();
			const path = (window.location.pathname || "").toLowerCase();
			if ((page === "workspaces" || page === "workspace") && name.includes("ecommerce")) {
				return true;
			}
			if (path.includes("ecommerce-store")) {
				return true;
			}
			return Boolean(document.querySelector(".custom-block-widget-box, .widget.dashboard-graph"));
		} catch (e) { return false; }
	}

	function collectCustomBlockRoots() {
		const roots = [document];
		document.querySelectorAll(".custom-block-widget-box, .widget-body").forEach((el) => {
			if (el.shadowRoot) roots.push(el.shadowRoot);
			el.querySelectorAll("*").forEach((child) => {
				if (child.shadowRoot) roots.push(child.shadowRoot);
			});
		});
		return roots;
	}

	function updateOverviewFallbackDOM() {
		const roots = collectCustomBlockRoots();
		let hasOverview = false;
		for (const root of roots) {
			if (root.querySelector && root.querySelector("#shp-total-sales")) {
				hasOverview = true;
				break;
			}
		}
		if (!hasOverview) return;

		frappe.call({
			method: "ecommerce_store.api.store.get_shopify_dashboard_data",
			callback: function (r) {
				if (!r || !r.message || r.message.status !== "success") return;
				const d = r.message.data;
				for (const root of collectCustomBlockRoots()) {
					if (!root.querySelector) continue;
					const salesEl = root.querySelector("#shp-total-sales");
					if (!salesEl) continue;

					const nameEl = root.querySelector("#shp-store-name");
					if (nameEl) nameEl.textContent = d.store_name;

					salesEl.textContent = (d.currency_symbol || "") + " " + Number(d.total_sales || 0).toLocaleString("en-US", { minimumFractionDigits: 2 });

					const ordersEl = root.querySelector("#shp-total-orders");
					if (ordersEl) ordersEl.textContent = d.total_orders;

					const pendingEl = root.querySelector("#shp-pending-orders");
					if (pendingEl) pendingEl.textContent = d.pending_orders;

					const prodEl = root.querySelector("#shp-active-products");
					if (prodEl) prodEl.textContent = d.active_products;

					const custEl = root.querySelector("#shp-total-customers");
					if (custEl) custEl.textContent = d.total_customers;

					const banner = root.querySelector("#shp-action-banner");
					const actionTitle = root.querySelector("#shp-action-title");
					const actionDesc = root.querySelector("#shp-action-desc");
					const actionBtn = root.querySelector("#shp-action-btn");
					if (banner) {
						if (d.pending_orders > 0) {
							banner.style.display = "flex";
							if (actionTitle) actionTitle.textContent = d.pending_orders + " Orders Need Fulfillment";
							if (actionDesc) actionDesc.textContent = "You have " + d.pending_orders + " pending customer order(s) awaiting courier shipment.";
							if (actionBtn) {
								actionBtn.href = "/app/store-order?order_status=Pending";
								actionBtn.textContent = "Fulfill Orders";
							}
						} else if (d.low_stock_products > 0) {
							banner.style.display = "flex";
							if (actionTitle) actionTitle.textContent = d.low_stock_products + " Products Low on Stock";
							if (actionDesc) actionDesc.textContent = "Inventory for some items has reached the reorder threshold.";
							if (actionBtn) {
								actionBtn.href = "/app/product?stock_quantity=<=5";
								actionBtn.textContent = "Restock Items";
							}
						} else {
							banner.style.display = "none";
						}
					}
				}
			}
		});
	}

	function refreshWorkspaceCharts() {
		try {
			const pageWidgets = frappe.workspace && frappe.workspace.current_page && frappe.workspace.current_page.widget_group && frappe.workspace.current_page.widget_group.widgets;
			if (Array.isArray(pageWidgets)) {
				pageWidgets.forEach((w) => {
					if (w && w.widget_type === "chart" && typeof w.refresh === "function") {
						try { w.refresh(); } catch (e) {}
					}
				});
				return;
			}
			const charts = (window.cur_page && cur_page.page && cur_page.page.wrapper)
				? cur_page.page.wrapper.find(".widget.dashboard-graph")
				: $(".widget.dashboard-graph");
			charts.each(function () {
				const btn = $(this).find('.widget-control [data-action="action-refresh"]').first();
				if (btn.length) btn.trigger("click");
			});
		} catch (e) {}
	}

	let isRefreshingWorkspace = false;
	let lastChartRefreshAt = 0;
	function refreshWorkspaceWidgets(forceCharts = false) {
		try {
			if (document.visibilityState !== "visible") return;
			if (!isEcommerceWorkspace()) return;
			if (isRefreshingWorkspace) return;
			isRefreshingWorkspace = true;

			if (typeof window.__ec_refresh_shopify_overview === "function") {
				try { window.__ec_refresh_shopify_overview(); } catch (e) {}
			} else {
				updateOverviewFallbackDOM();
			}

			const now = Date.now();
			if (forceCharts || now - lastChartRefreshAt >= 15000) {
				lastChartRefreshAt = now;
				refreshWorkspaceCharts();
			}
		} catch (e) {} finally {
			setTimeout(() => { isRefreshingWorkspace = false; }, 300);
		}
	}

	let workspacePollTimer = null;
	function startWorkspaceAutoRefresh() {
		if (workspacePollTimer) return;
		workspacePollTimer = setInterval(function () {
			if (document.visibilityState !== "visible") return;
			refreshWorkspaceWidgets(false);
		}, 5000);
	}

	let realtimeDebounceTimer = null;
	function bindRealtimeListRefresh() {
		try {
			startWorkspaceAutoRefresh();
			if (!window.frappe || !frappe.realtime || frappe.__ec_realtime_bound) {
				// Still start polling even if realtime isn't ready yet.
				startListAutoRefresh();
				return;
			}
			frappe.__ec_realtime_bound = true;

			const handler = (data) => {
				const hinted = (data && (data.doctype || data.type || data.event)) || null;
				const map = {
					new_order: "Store Order",
					status_changed: "Store Order",
					product: "Product",
					stock: "Product",
					category: "Product Category",
					coupon: "Store Coupon",
				};
				const dt = map[hinted] || (REALTIME_DOCTYPES.has(hinted) ? hinted : null);
				if (realtimeDebounceTimer) clearTimeout(realtimeDebounceTimer);
				realtimeDebounceTimer = setTimeout(() => {
					refreshActiveList(dt);
					refreshWorkspaceWidgets(true);
				}, 300);
			};

			["ecommerce_store_updated", "orders_updated", "catalog_updated", "settings_updated", "list_update", "doc_update"].forEach((evt) => {
				try { frappe.realtime.on(evt, handler); } catch (e) {}
			});

			document.addEventListener("visibilitychange", () => {
				if (document.visibilityState === "visible") { refreshActiveList(); refreshWorkspaceWidgets(true); }
			});
			window.addEventListener("focus", () => { refreshActiveList(); refreshWorkspaceWidgets(true); });
			startListAutoRefresh();
		} catch (e) {
			startListAutoRefresh();
		}
	}

	removeDockSettings();
	enableDeskFullWidth();
	bindRealtimeListRefresh();

	$(document).ready(function () {
		enableDeskFullWidth();
		removeDockSettings();
		bindRealtimeListRefresh();
		setTimeout(runAllSidebarEnhancements, 20);
		setTimeout(runAllSidebarEnhancements, 100);
		setTimeout(runAllSidebarEnhancements, 300);
		setTimeout(runAllSidebarEnhancements, 700);
		setTimeout(runAllSidebarEnhancements, 1500);
	});

	$(document).on("sidebar_setup", function () {
		enableDeskFullWidth();
		setTimeout(runAllSidebarEnhancements, 30);
	});

	if (window.frappe && frappe.router) {
		frappe.router.on("change", function () {
			enableDeskFullWidth();
			setTimeout(runAllSidebarEnhancements, 50);
			setTimeout(function () {
				refreshActiveList();
				refreshWorkspaceWidgets(true);
			}, 150);
		});
	}

	// Observer on sidebar
	const observer = new MutationObserver(function (mutations) {
		if (isNestingSubmenu || isPinningSettings) return;
		for (const m of mutations) {
			if (m.addedNodes.length > 0) {
				setTimeout(runAllSidebarEnhancements, 40);
				break;
			}
		}
	});

	function attachObserver() {
		const target = document.querySelector(".body-sidebar");
		if (target) {
			observer.observe(target, { childList: true, subtree: true });
		} else {
			setTimeout(attachObserver, 300);
		}

		function attachDockObserver() {
			const dockTarget = document.getElementById("desk-dock") || document.querySelector(".dock");
			if (dockTarget) {
				const dockObserver = new MutationObserver(function () {
					removeDockSettings();
				});
				dockObserver.observe(dockTarget, { childList: true, subtree: true });
				removeDockSettings();
			} else {
				setTimeout(attachDockObserver, 300);
			}
		}
		attachDockObserver();
	}
	attachObserver();
})();
