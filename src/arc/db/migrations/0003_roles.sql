-- Application roles move from the environment into the database, per company.
ALTER TABLE memberships ADD COLUMN IF NOT EXISTS application_role VARCHAR(50) NOT NULL DEFAULT 'employee'
    CHECK (application_role IN ('company_administrator', 'operations_user', 'employee'));
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_platform_admin BOOLEAN NOT NULL DEFAULT FALSE;

-- Demo people seeded before this kept their role in the environment; put it back.
UPDATE memberships SET application_role = 'company_administrator'
    WHERE id = user_id AND id LIKE 'ref-%-company-admin';
UPDATE memberships SET application_role = 'operations_user'
    WHERE id = user_id AND id LIKE 'ref-%-ops-user';
UPDATE users SET is_platform_admin = TRUE
    WHERE id = 'ref-platform-admin' AND email = 'platform-admin@arc-reference.example.com';
