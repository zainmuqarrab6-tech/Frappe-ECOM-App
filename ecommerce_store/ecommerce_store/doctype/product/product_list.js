frappe.listview_settings['Product'] = {
    onload: function(listview) {
        if (listview.__ec_auto_refresh) return;
        listview.__ec_auto_refresh = true;
        const refresh = () => {
            try {
                if (document.visibilityState !== 'visible') return;
                if (listview && !listview.__ec_refreshing && typeof listview.refresh === 'function') {
                    listview.__ec_refreshing = true;
                    Promise.resolve(listview.refresh()).catch(() => {}).finally(() => { listview.__ec_refreshing = false; });
                }
            } catch (e) {}
        };
        // Poll fallback (works even when realtime/socket is unavailable)
        listview.__ec_poll = setInterval(refresh, 8000);
        document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') refresh(); });
        window.addEventListener('focus', refresh);

        // Realtime (best effort)
        try {
            if (frappe.realtime) {
                const handler = () => refresh();
                ['orders_updated','catalog_updated','settings_updated','list_update'].forEach(evt => {
                    try { frappe.realtime.on(evt, handler); } catch (e) {}
                });
            }
        } catch (e) {}
    },
    add_fields: ['price', 'status', 'is_in_stock', 'stock_quantity', 'track_inventory'],
    get_indicator: function(doc) {
        if (doc.status === "Draft") {
            return [__("Draft"), "yellow", "status,=,Draft"];
        } else if (doc.status === "Archived") {
            return [__("Archived"), "gray", "status,=,Archived"];
        } else if (!doc.is_in_stock || (doc.track_inventory && doc.stock_quantity <= 0)) {
            return [__("Out of Stock"), "red", "is_in_stock,=,0"];
        } else if (doc.track_inventory && doc.stock_quantity <= 5) {
            return [__("Low Stock ({0})", [doc.stock_quantity]), "orange", "stock_quantity,<=,5"];
        } else {
            return [__("Active ({0} in stock)", [doc.stock_quantity]), "green", "status,=,Active"];
        }
    }
};
