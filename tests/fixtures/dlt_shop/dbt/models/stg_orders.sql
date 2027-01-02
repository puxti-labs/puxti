select id, amount from {{ source('raw', 'shop_orders') }}
