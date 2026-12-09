frappe.listview_settings['Store Order'] = {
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
    add_fields: ['order_status', 'payment_status', 'grand_total', 'customer_name'],
    get_indicator: function(doc) {
        if (doc.order_status === "Delivered") {
            return [__("Delivered"), "green", "order_status,=,Delivered"];
        } else if (doc.order_status === "Cancelled") {
            return [__("Cancelled"), "red", "order_status,=,Cancelled"];
        } else if (doc.order_status === "Shipped") {
            return [__("Shipped"), "blue", "order_status,=,Shipped"];
        } else if (doc.order_status === "Confirmed" || doc.order_status === "Processing") {
            return [__(doc.order_status), "orange", "order_status,=," + doc.order_status];
        } else {
            return [__("Pending"), "yellow", "order_status,=,Pending"];
        }
    }
};

