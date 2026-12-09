frappe.listview_settings['Product Category'] = {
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
        listview.__ec_poll = setInterval(refresh, 8000);
        document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') refresh(); });
        window.addEventListener('focus', refresh);
        try {
            if (frappe.realtime) {
                const handler = () => refresh();
                ['orders_updated','catalog_updated','settings_updated','list_update'].forEach(evt => {
                    try { frappe.realtime.on(evt, handler); } catch (e) {}
                });
            }
        } catch (e) {}
    },
};
