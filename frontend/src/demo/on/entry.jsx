// The public site's entry. The front page and the recorded app never load each other.
import './fonts.css'

if (window.location.pathname === '/') import('./site/mount.jsx')
else import('../../main.jsx')
