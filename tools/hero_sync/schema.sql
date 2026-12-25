BEGIN;
REVOKE ALL ON DATABASE eab_heroes FROM PUBLIC;
GRANT CONNECT ON DATABASE eab_heroes TO eabheroes;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO eabheroes_owner;
SET LOCAL ROLE eabheroes_owner;

CREATE TABLE hero_source (
    code text PRIMARY KEY CHECK (code ~ '^c[0-9]{4,6}$'),
    data jsonb NOT NULL CHECK (data ?& ARRAY['slug','name_en','rarity']),
    changed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE hero_overrides (
    code text PRIMARY KEY REFERENCES hero_source,
    patch jsonb NOT NULL CHECK (jsonb_typeof(patch) = 'object'),
    note text NOT NULL CHECK (length(trim(note)) > 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE hero_history (
    code text NOT NULL,
    data jsonb NOT NULL,
    changed_at timestamptz NOT NULL,
    replaced_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE sync_runs (
    synced_at timestamptz NOT NULL DEFAULT now(),
    total integer NOT NULL,
    changed integer NOT NULL,
    korean_received integer NOT NULL,
    source_url text NOT NULL DEFAULT 'https://ceciliabot.github.io/data/HeroDatabase.json'
);
CREATE VIEW heroes AS
SELECT code, coalesce(data->>'name_ko',data->>'name_en') AS display_name,
       data->>'name_ko' AS name_ko, data->>'name_en' AS name_en,
       (data->>'rarity')::integer AS rarity, data->>'attribute' AS attribute,
       data->>'role' AS role, data->>'zodiac' AS zodiac, data->'base_stats' AS base_stats,
       data, corrected, changed_at
FROM (
    SELECT s.code, s.data || coalesce(o.patch,'{}') AS data, o.code IS NOT NULL AS corrected,
           greatest(s.changed_at, o.updated_at) AS changed_at
    FROM hero_source s LEFT JOIN hero_overrides o USING(code)
) merged;

CREATE FUNCTION public.sync_heroes(batch jsonb)
RETURNS TABLE(received int, mutations int, translations int)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    LOCK TABLE public.hero_source IN SHARE ROW EXCLUSIVE MODE;
    SELECT count(*), count(*) FILTER (WHERE value ? 'name_ko')
    INTO received, translations FROM jsonb_each(batch);
    IF received < 397 OR EXISTS (SELECT FROM public.hero_source WHERE NOT batch ? code) THEN
        RAISE EXCEPTION 'Incomplete directory or removed codes. Inspect before updating.';
    END IF;
    INSERT INTO public.hero_history(code, data, changed_at)
    SELECT code, data, changed_at FROM public.hero_source
    WHERE data IS DISTINCT FROM (data || (batch -> code));

    INSERT INTO public.hero_source AS s(code, data)
    SELECT key, value FROM jsonb_each(batch)
    ON CONFLICT (code) DO UPDATE SET data = s.data || excluded.data, changed_at = now()
    WHERE s.data IS DISTINCT FROM (s.data || excluded.data);
    GET DIAGNOSTICS mutations = ROW_COUNT;
    INSERT INTO public.sync_runs(total, changed, korean_received) VALUES (received, mutations, translations);
    RETURN NEXT;
END;
$$;
REVOKE ALL ON FUNCTION public.sync_heroes(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sync_heroes(jsonb) TO eabheroes;
COMMIT;
