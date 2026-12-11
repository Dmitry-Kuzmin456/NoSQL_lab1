UNWIND range(1, $products) AS number
CREATE (:Product {
    id: 'product-' + toString(number),
    name: 'Товар ' + toString(number),
    price: toFloat(number),
    quantity: number % 11,
    orders_count: number % 97,
    created_at: datetime('2026-01-01T12:00:00Z') + duration({days: number % 21})
})
