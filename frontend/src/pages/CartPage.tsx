import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError } from "../api/client";
import {
  addFavourite,
  checkout,
  clearCart,
  getCartRecommendations,
  removeCartItem,
  removeFavourite,
  setCartQuantity,
} from "../api/shop";
import type { Product } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { ProductCard } from "../components/ProductCard";
import { formatPrice } from "../lib/format";
import { usePaths } from "../routing";

export function CartPage() {
  const navigate = useNavigate();
  const { cart, favouriteIds, cartIds, refreshShop } = useAuth();
  const paths = usePaths();
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [recommendations, setRecommendations] = useState<Product[]>([]);
  const [loadingRecommendations, setLoadingRecommendations] = useState(false);
  const [recBusyId, setRecBusyId] = useState<string | null>(null);
  const items = cart?.items ?? [];

  const cartProductKey = useMemo(
    () =>
      items
        .map((item) => item.product_id)
        .sort()
        .join(","),
    [items],
  );

  useEffect(() => {
    if (!cartProductKey) {
      setRecommendations([]);
      setLoadingRecommendations(false);
      return;
    }

    let cancelled = false;
    setLoadingRecommendations(true);
    getCartRecommendations(6)
      .then((result) => {
        if (!cancelled) setRecommendations(result.items);
      })
      .catch(() => {
        if (!cancelled) setRecommendations([]);
      })
      .finally(() => {
        if (!cancelled) setLoadingRecommendations(false);
      });

    return () => {
      cancelled = true;
    };
  }, [cartProductKey]);

  async function changeQty(productId: string, quantity: number) {
    try {
      await setCartQuantity(productId, quantity);
      await refreshShop();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Не удалось обновить корзину");
    }
  }

  async function toggleFavourite(product: Product) {
    setRecBusyId(product.id);
    try {
      if (favouriteIds.has(product.id)) {
        await removeFavourite(product.id);
      } else {
        await addFavourite(product.id);
      }
      await refreshShop();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Не удалось обновить избранное");
    } finally {
      setRecBusyId(null);
    }
  }

  async function addRecommendedToCart(product: Product) {
    setRecBusyId(product.id);
    try {
      await setCartQuantity(product.id, 1);
      await refreshShop();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Не удалось добавить в корзину");
    } finally {
      setRecBusyId(null);
    }
  }

  async function onCheckout() {
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const result = await checkout();
      await refreshShop();
      setMessage(`Оформлено заявок: ${result.total_orders}`);
      navigate(paths.orders);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Не удалось оформить");
    } finally {
      setBusy(false);
    }
  }

  if (items.length === 0) {
    return (
      <div className="card empty">
        <p>Корзина пустая</p>
        <p>
          <Link to={paths.catalog}>В каталог</Link>
        </p>
      </div>
    );
  }

  return (
    <>
      <div className="page-head">
        <h1>Корзина</h1>
        <button
          type="button"
          className="btn btn--danger"
          onClick={() =>
            void clearCart()
              .then(refreshShop)
              .catch((err: unknown) =>
                setError(err instanceof ApiError ? err.message : "Не удалось очистить"),
              )
          }
        >
          Очистить
        </button>
      </div>
      {error ? <p className="error">{error}</p> : null}
      {message ? <p className="ok">{message}</p> : null}
      {cart?.has_unavailable_items ? (
        <p className="error">Часть позиций недоступна в нужном количестве</p>
      ) : null}
      <div className="list" style={{ marginTop: 16 }}>
        {items.map((item) => (
          <article key={item.product_id} className="card row">
            <div className="row__main">
              {item.product ? (
                <Link to={paths.product(item.product_id)}>{item.product.name}</Link>
              ) : (
                <span>Товар недоступен</span>
              )}
              <span className="muted">
                {item.is_available
                  ? `Сумма: ${formatPrice(item.subtotal)}`
                  : `Доступно: ${item.available_stock}`}
              </span>
            </div>
            <div className="row__actions">
              <input
                className="qty"
                type="number"
                min={1}
                value={item.quantity}
                onChange={(event) => {
                  const value = Number(event.target.value);
                  if (Number.isFinite(value) && value >= 1) {
                    void changeQty(item.product_id, value);
                  }
                }}
              />
              <button
                type="button"
                className="btn btn--danger"
                onClick={() => void removeCartItem(item.product_id).then(refreshShop)}
              >
                Удалить
              </button>
            </div>
          </article>
        ))}
      </div>
      <div className="card row" style={{ marginTop: 16 }}>
        <div className="price">Итого: {formatPrice(cart?.total_amount ?? "0")}</div>
        <button
          type="button"
          className="btn btn--primary"
          disabled={busy || Boolean(cart?.has_unavailable_items)}
          onClick={() => void onCheckout()}
        >
          {busy ? "Оформляем…" : "Оформить"}
        </button>
      </div>

      {loadingRecommendations || recommendations.length > 0 ? (
        <section className="cart-recommendations">
          <div className="cart-recommendations__head">
            <h2>Подойдёт сразу к вашим товарам</h2>
            <p className="muted">
              Товары, которые часто выбирают вместе с позициями в вашей корзине
            </p>
          </div>
          {loadingRecommendations ? (
            <div className="grid">
              {Array.from({ length: 3 }, (_, index) => (
                <div key={index} className="skeleton" />
              ))}
            </div>
          ) : (
            <div className="grid">
              {recommendations.map((product) => (
                <ProductCard
                  key={product.id}
                  product={product}
                  inFavourites={favouriteIds.has(product.id)}
                  inCart={cartIds.has(product.id)}
                  busy={recBusyId === product.id}
                  onFavourite={() => void toggleFavourite(product)}
                  onCart={() => void addRecommendedToCart(product)}
                />
              ))}
            </div>
          )}
        </section>
      ) : null}
    </>
  );
}
