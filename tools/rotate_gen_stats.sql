-- SPDX-FileCopyrightText: 2026 Tazlin
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Executed in one transaction by gen_stats_archive.py. One outstanding batch at a time.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
CREATE TABLE IF NOT EXISTS gen_stat_archives (
    batch uuid PRIMARY KEY DEFAULT gen_random_uuid(), rotated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    manifest_sha256 text, released_at timestamptz
);
-- What each released batch contributed to the lifetime counters. A release compares them without reading old archives.
CREATE TABLE IF NOT EXISTS gen_stat_archive_counts (
    batch uuid NOT NULL REFERENCES gen_stat_archives, dataset text NOT NULL, model varchar(255) NOT NULL,
    requests bigint NOT NULL, quantity bigint NOT NULL,
    PRIMARY KEY (batch, dataset, model)
);
CREATE OR REPLACE FUNCTION frozen_stat_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Detached statistics are read only';
END;
$$;

DO $$
DECLARE
    t text;
    ds text;
    seq regclass;
    is_partitioned boolean;
    replacement regclass;
BEGIN
    IF EXISTS (SELECT FROM gen_stat_archives WHERE released_at IS NULL) THEN
        RAISE EXCEPTION 'Export and release the outstanding batch first';
    END IF;
    IF (SELECT count(*) FROM gen_stat_progress WHERE ready AND dataset IN ('image','text')) <> 2 THEN
        RAISE EXCEPTION 'Bootstrap both datasets before rotation';
    END IF;

    -- Serialize with capture replay before taking the raw table locks.
    PERFORM pg_advisory_xact_lock(hashtext('gen_stats:text'));
    PERFORM pg_advisory_xact_lock(hashtext('gen_stats:image'));
    LOCK TABLE text_gen_stats, image_gen_stats, image_gen_stats_post_processors,
               image_gen_stats_loras, image_gen_stats_tis, image_gen_stats_controlnet IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT FROM gen_stat_capture_failures) THEN
        RAISE EXCEPTION 'Unresolved generation statistic capture failures. Repair and refresh before rotating.';
    END IF;
    FOREACH t IN ARRAY ARRAY['text_gen_stats', 'image_gen_stats', 'image_gen_stats_post_processors',
                             'image_gen_stats_loras', 'image_gen_stats_tis', 'image_gen_stats_controlnet'] LOOP
        ds := split_part(t, '_', 1);
        SELECT relkind = 'p' INTO is_partitioned FROM pg_class WHERE oid = t::regclass;
        IF t IN ('text_gen_stats','image_gen_stats') AND NOT EXISTS (
            SELECT FROM pg_trigger WHERE tgrelid = t::regclass AND tgname = 'capture_gen_stat' AND tgenabled IN ('O', 'A')
        ) THEN
            RAISE EXCEPTION 'Missing insert capture on %', t;
        END IF;
        IF is_partitioned THEN
            EXECUTE format('ALTER TABLE %I DETACH PARTITION %I', t, t || '_active');
            EXECUTE format('ALTER TABLE %I RENAME TO %I', t || '_active', t || '_frozen');
        ELSE
            -- Preserve serial sequences, including their current values. No copy or validation
            -- of the legacy heap. Refuse layouts whose ownership or privileges would change.
            IF EXISTS (SELECT FROM pg_class WHERE oid = t::regclass AND
                (relowner <> current_user::regrole OR relrowsecurity)) THEN
                RAISE EXCEPTION 'Check owner or row security on % before conversion', t;
            END IF;
            seq := pg_get_serial_sequence(t, 'id');
            IF seq IS NULL THEN
                RAISE EXCEPTION 'Expected serial id on %', t;
            END IF;
            EXECUTE format('ALTER TABLE %I RENAME TO %I', t, t || '_frozen');
            EXECUTE format('CREATE TABLE %I (LIKE %I INCLUDING ALL) PARTITION BY RANGE(id)', t, t || '_frozen');
            EXECUTE format('ALTER SEQUENCE %s OWNED BY %I.id', seq, t);
            IF t IN ('text_gen_stats', 'image_gen_stats') THEN
                EXECUTE format('DROP TRIGGER capture_gen_stat ON %I', t || '_frozen');
                EXECUTE format('CREATE TRIGGER capture_gen_stat AFTER INSERT ON %I FOR EACH ROW EXECUTE FUNCTION capture_gen_stat(%L)', t, ds);
            END IF;
        END IF;
        EXECUTE format('CREATE TRIGGER frozen_stat_guard BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I
                        FOR EACH STATEMENT EXECUTE FUNCTION frozen_stat_guard()', t || '_frozen');
        EXECUTE format('CREATE TABLE %I PARTITION OF %I DEFAULT', t || '_active', t);
        -- LIKE and PARTITION OF apply the creator's defaults. Compare the replacement
        -- parent on conversion and the new active partition on subsequent rotations.
        replacement := (CASE WHEN is_partitioned THEN t || '_active' ELSE t END)::regclass;
        IF EXISTS (
            SELECT FROM pg_class c
            CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
            WHERE c.oid IN (replacement, (t || '_frozen')::regclass)
            GROUP BY a.grantor, a.grantee, a.privilege_type, a.is_grantable
            HAVING count(DISTINCT c.oid) <> 2
        ) THEN
            RAISE EXCEPTION 'Grants on % would change. Review the existing grants and default privileges before rotating.', t;
        END IF;
        -- Column grants are separate from relacl and cannot come from table defaults.
        IF EXISTS (SELECT FROM pg_attribute WHERE attrelid = (t || '_frozen')::regclass AND cardinality(attacl) > 0) THEN
            RAISE EXCEPTION 'Column grants on % would be lost during rotation.', t;
        END IF;
        IF t NOT IN ('text_gen_stats', 'image_gen_stats') THEN
            -- Parent and children are always inserted in one transaction and rotate together.
            EXECUTE format('ALTER TABLE %I ADD FOREIGN KEY (imgstat_id) REFERENCES image_gen_stats_active(id) ON DELETE CASCADE',
                           t || '_active');
        END IF;
    END LOOP;
    INSERT INTO gen_stat_archives DEFAULT VALUES;
END;
$$;

-- A view tracks relation OIDs across a rename. Bind it back to the new parents.
CREATE OR REPLACE VIEW gen_stat_rows AS
SELECT 'text'::text AS dataset, finished, model, max_length::bigint AS quantity, id AS source_id FROM text_gen_stats
UNION ALL
SELECT 'image', finished, model, width::bigint * height * steps, id FROM image_gen_stats;
