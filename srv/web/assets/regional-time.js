(function () {
    const root = document.documentElement;
    const formatters = new Map();

    function parts(value, timeZone, includeSeconds, hourFormat, dateOnly, longDate) {
        const key = [timeZone, includeSeconds, hourFormat, dateOnly, longDate].join('|');
        if (!formatters.has(key)) {
            const options = dateOnly
                ? {year: 'numeric', month: longDate ? 'long' : '2-digit', day: '2-digit'}
                : {hour: '2-digit', minute: '2-digit', hourCycle: hourFormat === '12' ? 'h12' : 'h23',
                    ...(includeSeconds && {second: '2-digit'})};
            formatters.set(key, new Intl.DateTimeFormat('en-US', {...options, timeZone}));
        }
        return Object.fromEntries(formatters.get(key).formatToParts(value).map(({type, value}) => [type, value]));
    }

    function date(value, {timeZone, format = root.dataset.opsDateFormat || 'ymd'} = {}) {
        const {year, month, day} = parts(value, timeZone, false, '', true, format === 'long');
        if (format === 'mdy') return month + '/' + day + '/' + year;
        if (format === 'dmy') return day + '/' + month + '/' + year;
        if (format === 'long') return month + ' ' + Number(day) + ', ' + year;
        return year + '-' + month + '-' + day;
    }

    function time(value, {timeZone, seconds = true, hours = root.dataset.opsHourFormat || '24'} = {}) {
        const {hour, minute, second, dayPeriod} = parts(value, timeZone, seconds, hours, false, false);
        return (hours === '12' ? Number(hour) : hour) + ':' + minute
            + (seconds ? ':' + second : '') + (dayPeriod ? ' ' + dayPeriod : '');
    }

    function dateTime(value, options) {
        return date(value, options) + ' ' + time(value, options);
    }

    window.OpsRegionalTime = {date, time, dateTime};
})();
