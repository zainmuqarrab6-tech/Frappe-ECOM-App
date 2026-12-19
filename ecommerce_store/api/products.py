import mimetypes
import os
import re
import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle

GENERIC_ERROR = _("An unexpected error occurred. Please try again.")

def _safe_error(context="products api error"):
    frappe.log_error(title=context, message=frappe.get_traceback())
    return {"status":"error","message":GENERIC_ERROR}


def _resolve_media_url(path, site=None):
    """Resolve product image URL with site-aware path handling."""
    if not path:
        return None
    val = str(path).strip()
    # Security: only allow known URL schemes or relative paths
    if val.startswith(("http://", "https://")):
        from ecommerce_store.api.manager import _is_allowed_frontend_url
        origin = val.split("://", 1)[1].split("/", 1)[0]
        if origin in ("localhost", "127.0.0.1"):
            return val
        # For other origins, require explicit configuration
        return None
    if val.startswith("/api/") or val.startswith("/files/"):
        # Relative paths within Frappe — safe to resolve via get_url
        return frappe.utils.get_url(val)
    # For site-relative paths, prepend site context if available
    if site and not val.startswith("/"):
        val = "/" + site + val
    # For any other path, use get_url which handles site-relative paths safely
    return frappe.utils.get_url(val)


def _parse_tags(tags_str):
    """Parse comma-separated tags string into cleaned list."""
    if not tags_str:
        return []
    return [t.strip() for t in str(tags_str).split(",") if t.strip()]


def _build_price_filter(min_price, max_price):
    """Build price range filter for product queries."""
    filters = {}
    if min_price is not None:
        try:
            min_p = float(min_price)
            if "price" not in filters:
                filters["price"] = ["ifnull", ["price", 0], ">", min_p]
            else:
                existing = filters["price"]
                if isinstance(existing, list):
                    filters["price"] = ["and", existing, ["ifnull", ["price", 0], ">", min_p]]
                else:
                    filters["price"] = ["and", ["ifnull", ["price", 0], ">", min_p], existing]
        except (ValueError, TypeError):
            pass
    if max_price is not None:
        try:
            max_p = float(max_price)
            if "price" not in filters:
                filters["price"] = ["ifnull", ["price", 999999], "<", max_p]
            else:
                existing = filters["price"]
                if isinstance(existing, list):
                    filters["price"] = ["and", existing, ["ifnull", ["price", 999999], "<", max_p]]
                else:
                    filters["price"] = ["and", ["ifnull", ["price", 999999], "<", max_p], existing]
        except (ValueError, TypeError):
            pass
    return filters


@frappe.whitelist(allow_guest=True)
def get_media(site=None, file=None):
    """Serve a public uploaded file from a specific store site without needing subdomain DNS."""
    if not site or not file:
        frappe.throw(_("Missing file parameters"), frappe.DoesNotExistError)

    clean_site = os.path.basename(str(site).strip())
    clean_file = os.path.basename(str(file).strip())
    if not clean_site or not clean_file:
        frappe.throw(_("Invalid file parameters"), frappe.DoesNotExistError)

    from frappe.utils import get_bench_path
    file_path = os.path.join(get_bench_path(), "sites", clean_site, "public", "files", clean_file)
    if not os.path.isfile(file_path):
        frappe.throw(_("File not found"), frappe.DoesNotExistError)

    mime, _enc = mimetypes.guess_type(file_path)
    with open(file_path, "rb") as f:
        data = f.read()

    frappe.local.response.filename = clean_file
    frappe.local.response.filecontent = data
    frappe.local.response.type = "download"
    frappe.local.response.display_content_as = "inline"
    if mime:
        frappe.local.response.content_type = mime


@frappe.whitelist(allow_guest=True)
def get_products(category=None, brand=None, tag=None, search=None, sort_by="recent", 
                 min_price=None, max_price=None, is_featured=None, page=1, limit=20):
    """
    Returns filtered and paginated list of active products for storefront.
    Supports price range filtering, tag filtering, and multiple sort options.
    """
    try:
        throttle(120, 60)
        page = int(page)
        limit = min(int(limit), 100)
        start = (page - 1) * limit
        
        # Build filters dict
        filters = {"is_active": 1}
        
        # Featured products filter
        if is_featured in [1, "1", True, "true"]:
            filters["is_featured"] = 1
        
        # Category filter
        if category:
            filters["category"] = category
        
        # Brand filter
        if brand:
            filters["brand"] = brand
        
        # Tag filter - search within tags field
        if tag:
            filters["tags"] = ["like", f"%{tag}%"]
        
        # Price range filter
        price_filters = _build_price_filter(min_price, max_price)
        filters.update(price_filters)
        
        # Build OR search filters
        or_filters = []
        if search:
            search_pattern = f"%{search}%"
            or_filters = [
                ["title", "like", search_pattern],
                ["sku", "like", search_pattern],
                ["tags", "like", search_pattern],
                ["short_description", "like", search_pattern]
            ]
            
        # Sort configuration
        order_by_map = {
            "recent": "creation desc",
            "price_low_to_high": "price asc",
            "price_high_to_low": "price desc",
            "title_asc": "title asc",
            "title_desc": "title desc"
        }
        order_by = order_by_map.get(sort_by, "creation desc")
        
        # Fields to fetch
        fields = [
            "name", "title", "route_slug", "sku", "category", "brand", 
            "price", "compare_at_price", "is_in_stock", "stock_quantity", 
            "primary_image", "short_description", "is_featured", "has_variants", "tags"
        ]
        
        # Fetch products
        products = frappe.get_all(
            "Product",
            filters=filters,
            or_filters=or_filters if or_filters else None,
            fields=fields,
            order_by=order_by,
            start=start,
            page_length=limit
        )
        
        # Count total - handle both filtered and search cases
        if or_filters:
            total_count = len(frappe.get_all(
                "Product",
                filters=filters,
                or_filters=or_filters,
                pluck="name"
            ))
        else:
            total_count = frappe.db.count("Product", filters=filters)
        
        # Attach enhanced data to each product
        for p in products:
            # Resolve primary image URL with site awareness
            p["primary_image_url"] = _resolve_media_url(p.get("primary_image"))
                
            # Parse tags into list
            raw_tags = p.get("tags") or ""
            p["tags_list"] = _parse_tags(raw_tags)
                
            # Enhanced stock status
            p["stock_status"] = "In Stock" if p.get("is_in_stock") and p.get("stock_quantity", 0) > 0 else "Out of Stock"
            p["low_stock"] = p.get("track_inventory") and p.get("stock_quantity", 0) <= 5
                
            # Price display info
            p["display_price"] = p.get("price")
            if p.get("compare_at_price") and p.get("compare_at_price") > p.get("price", 0):
                p["on_sale"] = True
                p["sale_price"] = p.get("price")
                p["regular_price"] = p.get("compare_at_price")
            else:
                p["on_sale"] = False
                
        return {
            "status": "success",
            "data": products,
            "pagination": {
                "page": page,
                "limit": limit,
                "total_items": total_count,
                "total_pages": (total_count + limit - 1) // limit if total_count > 0 else 1
            }
        }
    except Exception:
        return _safe_error("get_products error")


@frappe.whitelist(allow_guest=True)
def get_product_detail(slug_or_id=None, product_id=None, slug=None, id=None, **kwargs):
    """
    Returns full product details, gallery images, Shopify options, and variants.
    Enhanced with better image handling, variant options, and SEO data.
    """
    try:
        throttle(120, 60)
        target = slug_or_id or product_id or slug or id
        if not target:
            return {"status": "error", "message": _("Product slug or ID is required"), "code": 400}

        product_name = None
        if frappe.db.exists("Product", target):
            product_name = target
        else:
            product_name = frappe.db.get_value("Product", {"route_slug": target, "is_active": 1}, "name")
            
        if not product_name:
            return {"status": "error", "message": _("Product not found"), "code": 404}
            
        doc = frappe.get_doc("Product", product_name)
        
        # Build gallery images with full URLs
        images = []
        if doc.primary_image:
            images.append({
                "image": doc.primary_image,
                "url": _resolve_media_url(doc.primary_image),
                "alt_text": doc.title,
                "is_primary": 1
            })
            
        for img in (doc.images or []):
            images.append({
                "image": img.image,
                "url": _resolve_media_url(img.image),
                "alt_text": img.alt_text or doc.title,
                "is_primary": img.is_primary if img.is_primary else 0
            })
            
        # Shopify Options with validation
        options = []
        for opt in (doc.options or []):
            raw_vals = opt.option_values or ""
            parsed_vals = [v.strip() for v in str(raw_vals).split(",") if v.strip()]
            options.append({
                "name": opt.option_name,
                "values": parsed_vals,
                "max_selections": getattr(opt, "max_selections", 1)
            })
            
        # Shopify Variants with stock tracking
        variants = []
        for v in (doc.variants or []):
            if not getattr(v, "is_active", 1):
                continue
            # Calculate stock status
            track = getattr(v, "track_inventory", 0)
            qty = getattr(v, "stock_quantity", 0)
            in_stock = not track or qty > 0
            continue_selling = getattr(v, "continue_selling_out_of_stock", 0)
            
            variants.append({
                "id": v.name,
                "title": v.title,
                "sku": v.sku,
                "price": v.price,
                "compare_at_price": v.compare_at_price,
                "stock_quantity": qty,
                "is_in_stock": in_stock and (continue_selling or qty > 0),
                "continue_selling_out_of_stock": continue_selling,
                "image": frappe.utils.get_url(v.image) if v.image else None,
                "barcode": v.barcode,
                "weight": getattr(v, "weight", 0),
                "weight_unit": getattr(v, "weight_unit", "kg"),
                "options": {
                    "option1": {"name": getattr(v, "option1_name", ""), "value": getattr(v, "option1_value", "")} if getattr(v, "option1_name", None) else None,
                    "option2": {"name": getattr(v, "option2_name", ""), "value": getattr(v, "option2_value", "")} if getattr(v, "option2_name", None) else None,
                    "option3": {"name": getattr(v, "option3_name", ""), "value": getattr(v, "option3_value", "")} if getattr(v, "option3_name", None) else None,
                }
            })
            
        # Legacy attributes support
        attributes = []
        for attr in (doc.attributes or []):
            attributes.append({
                "attribute_name": attr.attribute_name,
                "attribute_value": attr.attribute_value
            })
            
        # Parse tags
        tags_list = _parse_tags(doc.tags)
        
        # SEO data
        seo_data = {
            "title": doc.seo_meta_title or doc.title,
            "description": doc.seo_meta_description or doc.short_description or ""
        }
        
        # Price summary
        price_summary = {
            "base_price": doc.price,
            "compare_at_price": doc.compare_at_price,
            "savings": round((doc.compare_at_price - doc.price), 2) if doc.compare_at_price and doc.compare_at_price > doc.price else 0,
            "discount_percent": round(((doc.compare_at_price - doc.price) / doc.compare_at_price) * 100, 1) if doc.compare_at_price and doc.compare_at_price > doc.price else 0
        }
        
        product_data = {
            "id": doc.name,
            "title": doc.title,
            "status": doc.status or "Active",
            "route_slug": doc.route_slug,
            "sku": doc.sku,
            "barcode": doc.barcode,
            "category": doc.category,
            "brand": doc.brand,
            "product_type": doc.product_type,
            "tags": tags_list,
            "price": doc.price,
            "compare_at_price": doc.compare_at_price,
            "charge_taxes": doc.charge_taxes,
            "is_in_stock": doc.is_in_stock,
            "stock_quantity": doc.stock_quantity if doc.track_inventory else 999,
            "track_inventory": doc.track_inventory,
            "continue_selling_out_of_stock": doc.continue_selling_out_of_stock,
            "is_physical_product": doc.is_physical_product,
            "weight": doc.weight,
            "weight_unit": doc.weight_unit or "kg",
            "has_variants": doc.has_variants,
            "options": options,
            "variants": variants,
            "attributes": attributes,
            "primary_image": doc.primary_image,
            "primary_image_url": _resolve_media_url(doc.primary_image),
            "images": images,
            "short_description": doc.short_description,
            "description": doc.description,
            "is_featured": doc.is_featured,
            "seo": seo_data,
            "price_summary": price_summary
        }
        
        return {"status": "success", "data": product_data}
    except Exception:
        return _safe_error("get_product_detail error")
@frappe.whitelist(allow_guest=True)
def get_categories():
    """Public category list for storefront."""
    try:
        rows = frappe.get_all(
            "Product Category",
            filters={"is_active": 1},
            fields=["name", "category_name", "route_slug", "parent_category", "category_image", "sort_order", "description"],
            order_by="sort_order asc, category_name asc",
            limit_page_length=200,
        )
        for r in rows:
            r["id"] = r.get("name")
            r["image_url"] = _resolve_media_url(r.get("category_image"))
        return {"status": "success", "data": rows}
    except Exception:
        return _safe_error("get_categories error")


@frappe.whitelist(allow_guest=True)
def get_brands():
    """Public brand list derived from active products."""
    try:
        rows = frappe.db.sql(
            """
            SELECT DISTINCT brand as name
            FROM `tabProduct`
            WHERE status='Active' AND COALESCE(brand,'') != ''
            ORDER BY brand ASC
            LIMIT 200
            """,
            as_dict=True,
        )
        data = [{"name": r["name"], "label": r["name"]} for r in rows if r.get("name")]
        return {"status": "success", "data": data}
    except Exception:
        return _safe_error("get_brands error")


@frappe.whitelist(allow_guest=True)
def get_featured_products(limit=8):
    """Public featured products."""
    try:
        limit = min(int(limit or 8), 24)
        rows = frappe.get_all(
            "Product",
            filters={"status": "Active", "is_featured": 1},
            fields=["name", "title", "route_slug", "price", "compare_at_price", "primary_image", "short_description", "stock_quantity", "is_in_stock", "category", "brand"],
            order_by="modified desc",
            limit_page_length=limit,
        )
        for r in rows:
            r["id"] = r.get("name")
            r["primary_image_url"] = _resolve_media_url(r.get("primary_image"))
        return {"status": "success", "data": rows}
    except Exception:
        return _safe_error("get_featured_products error")
