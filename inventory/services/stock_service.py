from ..models import Product, StockBalance, StockLedger

from organization.models import Branch
from notifications.services.notification_service import notify_admins_on_commit


def _stock_status(quantity, minimum):
    if quantity <= 0:
        return "OUT_OF_STOCK"
    return "LOW_STOCK" if quantity <= minimum else "GOOD"


def notify_stock_transition(branch, product, before, after):
    """Use the movement's locked balance snapshot, never a later stock read."""
    if not branch.is_active or not product.is_active:
        return
    minimum = product.minimum_stock
    status = _stock_status(after, minimum)
    if status == "GOOD" or status == _stock_status(before, minimum):
        return

    if status == "LOW_STOCK":
        title = "Low Stock Alert"
        message = (
            f"{product.name} stock at {branch.name} branch is low. "
            f"Available: {after:.2f} {product.unit}. Minimum stock: {minimum:.2f} {product.unit}."
        )
    else:
        title = "Out of Stock Alert"
        message = (
            f"{product.name} is out of stock at {branch.name} branch. "
            f"Available: {after:.2f} {product.unit}."
        )
    notify_admins_on_commit(
        notification_type="ALERT", title=title, message=message,
        module="INVENTORY", object_id=product.pk,
    )


def get_live_stock(params=None):
    params = params or {}

    search = params.get("search")
    category = params.get("category")
    status = params.get("status")
    branch = params.get("branch")

    products = (
        Product.objects
        .filter(is_active=True)
        .order_by("name")
    )

    if search:
        products = products.filter(
            name__icontains=search.strip()
        )

    if category:
        products = products.filter(
            category__iexact=category.strip()
        )

    # ------------------------------------------------------------
    # STOCK BALANCES
    # ------------------------------------------------------------

    stock_balances = StockBalance.objects.all()

    if isinstance(branch, list):
        if not branch:
            return []
        stock_balances = stock_balances.filter(branch_id__in=branch)
    elif branch:
        stock_balances = stock_balances.filter(
            branch_id=branch
        )

    # ------------------------------------------------------------
    # BUILD STOCK LOOKUP
    # ------------------------------------------------------------

    stock_lookup = {}

    for balance in stock_balances:
        product_id = balance.product_id

        stock_lookup[product_id] = (
            stock_lookup.get(product_id, 0)
            + balance.quantity
        )

    # ------------------------------------------------------------
    # BUILD RESPONSE
    # ------------------------------------------------------------

    stock_data = []

    for product in products:
        current_stock = stock_lookup.get(
            product.id,
            0,
        )

        stock_status = _stock_status(current_stock, product.minimum_stock)

        if status and status.upper() != stock_status:
            continue

        stock_data.append({
            "product": product.id,
            "product_name": product.name,
            "unit": product.unit,
            "current_stock": current_stock,
            "minimum_stock": product.minimum_stock,
            "status": stock_status,
        })

    return stock_data


def get_low_stock(params=None):
    """
    Return products whose stock is at or below minimum_stock.

    When branch is supplied, calculate stock separately for that
    branch. When branch is omitted, return low-stock results for
    every branch, with each branch reported separately.

    Products without a StockBalance record are treated as having
    zero stock for each branch included in the response.
    """

    params = params or {}

    search = params.get("search")
    category = params.get("category")
    branch = params.get("branch")

    # ------------------------------------------------------------
    # PRODUCTS
    # ------------------------------------------------------------

    products = (
        Product.objects
        .filter(is_active=True)
        .order_by("name")
    )

    if search:
        products = products.filter(
            name__icontains=search.strip()
        )

    if category:
        products = products.filter(
            category__iexact=category.strip()
        )

    # ------------------------------------------------------------
    # STOCK BALANCES
    # ------------------------------------------------------------

    stock_balances = (
        StockBalance.objects
        .select_related("product", "branch")
        .filter(
            product__is_active=True,
        )
    )

    if branch:
        stock_balances = stock_balances.filter(
            branch_id=branch
        )

    if search:
        stock_balances = stock_balances.filter(
            product__name__icontains=search.strip()
        )

    if category:
        stock_balances = stock_balances.filter(
            product__category__iexact=category.strip()
        )

    # ------------------------------------------------------------
    # BUILD BRANCH STOCK LOOKUP
    # ------------------------------------------------------------

    stock_lookup = {}

    for balance in stock_balances:
        stock_lookup[(balance.branch_id, balance.product_id)] = balance.quantity

    # A branch may have no balances, including after product filters.
    branches = Branch.objects.filter(is_active=True)
    if branch:
        branches = branches.filter(pk=branch)

    stock_data = []
    for branch_obj in branches:
        branch_id = branch_obj.pk
        for product in products:
            current_stock = stock_lookup.get(
                (branch_id, product.id),
                0,
            )

            if current_stock > product.minimum_stock:
                continue

            stock_status = (
                "OUT_OF_STOCK"
                if current_stock <= 0
                else "LOW_STOCK"
            )

            stock_data.append({
                "product": product.id,
                "product_name": product.name,
                "unit": product.unit,
                "branch": branch_id,
                "branch_name": branch_obj.name,
                "current_stock": current_stock,
                "minimum_stock": product.minimum_stock,
                "status": stock_status,
            })

    return stock_data


def get_stock_ledger(params=None):
    params = params or {}

    product = params.get("product")
    movement_type = params.get("movement_type")
    start_date = params.get("start_date")
    end_date = params.get("end_date")
    branch = params.get("branch")

    queryset = (
        StockLedger.objects
        .select_related(
            "branch",
            "product",
        )
        .order_by(
            "-movement_date",
            "-id",
        )
    )

    if isinstance(branch, list):
        queryset = queryset.filter(branch_id__in=branch)
    elif branch:
        queryset = queryset.filter(
            branch_id=branch
        )

    if product:
        queryset = queryset.filter(
            product_id=product
        )

    if movement_type:
        queryset = queryset.filter(
            movement_type=movement_type.upper()
        )

    if start_date:
        queryset = queryset.filter(
            movement_date__gte=start_date
        )

    if end_date:
        queryset = queryset.filter(
            movement_date__lte=end_date
        )

    return queryset