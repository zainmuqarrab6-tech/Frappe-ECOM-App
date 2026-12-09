import mimetypes
import os
import frappe
from frappe import _
from ecommerce_store.api.rate_limit_utils import throttle

GENERIC_ERROR = _("An unexpected error occurred. Please try again.")

def _safe_error(context="products api error"):
    frappe.log_error(title=context, message=frappe.get_traceback())
    return {"status":"error","message":GENERIC_ERROR}


def _resolve_media_url(path):
    if not path:
        return None
    val = str(path).strip()
    # Security: only allow known URL schemes or relative paths that get_url can safely resolve
    if val.startswith(("http://", "https://")):
        # Allow full URLs only if they match allowed origins (basic check)
        from ecommerce_store.api.manager import _is_allowed_frontend_url
        # Strip protocol for origin check
        origin = val.split("://", 1)[1].split("/", 1)[0]
        # Allow localhost and 127.0.0.1 for development
        if origin in ("localhost", "127.0.0.1"):
            return val
        # For other origins, require explicit configuration
        return None
    if val.startswith("/api/") or val.startswith("/files/"):
        # Relative paths within Frappe — safe to resolve via get_url
        return frappe.utils.get_url(val)
    # For any other path, use get_url which handles site-relative paths safely
    return frappe.utils.get_url(val)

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
def get_products(category=None, brand=None, tag=None, search=None, sort_by="recent", min_price=None, max_price=None, is_featured=None, page=1, limit=20):
    """
    Returns filtered and paginated list of active products for storefront.
    """
    try:
        throttle(120, 60)
        page = int(page)
        limit = min(int(limit), 100)
        start = (page - 1) * limit
        
        filters = {"is_active": 1}
        
        if is_featured in [1, "1", True, "true"]:
            filters["is_featured"] = 1
        if category:
            filters["category"] = category
        if brand:
            filters["brand"] = brand
        if tag:
            filters["tags"] = ["like", f"%{tag}%"]
        if min_price:
            filters["price"] = [">=", float(min_price)]
        if max_price:
            if "price" in filters:
                filters["price"] = ["between", [float(min_price), float(max_price)]]
            else:
                filters["price"] = ["<=", float(max_price)]
                
        or_filters = []
        if search:
            search_pattern = f"%{search}%"
            or_filters = [
                ["title", "like", search_pattern],
                ["sku", "like", search_pattern],
                ["tags", "like", search_pattern],
                ["short_description", "like", search_pattern]
            ]
            
        order_by_map = {
            "recent": "creation desc",
            "price_low_to_high": "price asc",
            "price_high_to_low": "price desc",
            "title_asc": "title asc",
            "title_desc": "title desc"
        }
        order_by = order_by_map.get(sort_by, "creation desc")
        
        fields = [
            "name", "title", "route_slug", "sku", "category", "brand", 
            "price", "compare_at_price", "is_in_stock", "stock_quantity", 
            "primary_image", "short_description", "is_featured", "has_variants", "tags"
        ]
        
        products = frappe.get_all(
            "Product",
            filters=filters,
            or_filters=or_filters if or_filters else None,
            fields=fields,
            order_by=order_by,
            start=start,
            page_length=limit
        )
        
        if or_filters:
            total_count = len(frappe.get_all(
                "Product",
                filters=filters,
                or_filters=or_filters,
                pluck="name"
            ))
        else:
            total_count = frappe.db.count("Product", filters=filters)
        
        # Attach image URLs and tags array
        for p in products:
            p["primary_image_url"] = _resolve_media_url(p.get("primary_image"))
                
            raw_tags = p.get("tags") or ""
            p["tags_list"] = [t.strip() for t in raw_tags.split(",") if t.strip()]
                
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
                "is_primary": img.is_primary
            })
            
        # Shopify Options
        options = []
        for opt in (doc.options or []):
            raw_vals = opt.option_values or ""
            options.append({
                "name": opt.option_name,
                "values": [v.strip() for v in raw_vals.split(",") if v.strip()]
            })
            
        # Shopify Variants
        variants = []
        for v in (doc.variants or []):
            if not getattr(v, "is_active", 1):
                continue
            variants.append({
                "id": v.name,
                "title": v.title,
                "sku": v.sku,
                "price": v.price,
                "compare_at_price": v.compare_at_price,
                "stock_quantity": v.stock_quantity,
                "image": frappe.utils.get_url(v.image) if v.image else None,
                "barcode": v.barcode,
                "weight": v.weight,
                "options": {
                    "option1": {"name": v.option1_name, "value": v.option1_value} if v.option1_name else None,
                    "option2": {"name": v.option2_name, "value": v.option2_value} if v.option2_name else None,
                    "option3": {"name": v.option3_name, "value": v.option3_value} if v.option3_name else None,
                }
            })
            
        # Legacy attributes support
        attributes = []
        for attr in (doc.attributes or []):
            attributes.append({
                "attribute_name": attr.attribute_name,
                "attribute_value": attr.attribute_value
            })
            
        raw_tags = doc.tags or ""
        tags_list = [t.strip() for t in raw_tags.split(",") if t.strip()]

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
            "primary_image_url": frappe.utils.get_url(doc.primary_image) if doc.primary_image else None,
            "images": images,
            "short_description": doc.short_description,
            "description": doc.description,
            "is_featured": doc.is_featured,
            "seo": {
                "title": doc.seo_meta_title or doc.title,
                "description": doc.seo_meta_description or doc.short_description or ""
            }
        }
        
        return {"status": "success", "data": product_data}
    except Exception:
        return _safe_error("get_product_detail error")

@frappe.whitelist(allow_guest=True)
def get_categories():
    """
    Returns list of all active categories.
    """
    try:
        categories = frappe.get_all(
            "Product Category",
            filters={"is_active": 1},
            fields=["name", "category_name", "route_slug", "category_image", "parent_category", "description"],
            order_by="sort_order asc, category_name asc"
        )
        for cat in categories:
            if cat.get("category_image"):
                cat["category_image_url"] = frappe.utils.get_url(cat["category_image"])
            else:
                cat["category_image_url"] = None
        return {"status": "success", "data": categories}
    except Exception:
        return _safe_error()

@frappe.whitelist(allow_guest=True)
def get_brands():
    """
    Returns list of all active brands.
    """
    try:
        brands = frappe.get_all(
            "Product Brand",
            filters={"is_active": 1},
            fields=["name", "brand_name", "route_slug", "logo", "description"],
            order_by="brand_name asc"
        )
        for b in brands:
            if b.get("logo"):
                b["logo_url"] = frappe.utils.get_url(b["logo"])
            else:
                b["logo_url"] = None
        return {"status": "success", "data": brands}
    except Exception:
        return _safe_error()

@frappe.whitelist(allow_guest=True)
def get_featured_products(limit=8):
    """
    Returns featured products for homepage sliders/grids.
    """
    return get_products(page=1, limit=limit, is_featured=1, sort_by="recent")
