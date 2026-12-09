(function () {
	var script = document.currentScript;
	var url = script && script.getAttribute('data-url');
	var dialog = document.getElementById('courseTasksDialog');
	var openButton = document.getElementById('courseTasksBtn');
	var closeButton = document.getElementById('courseTasksClose');
	if (!url || !dialog || !openButton) return;

	var timer = null;
	var requestPending = false;

	function csrfToken() {
		var value = document.cookie.split(';').map(function (item) {
			return item.trim();
		}).find(function (item) {
			return item.indexOf('csrftoken=') === 0;
		});
		return value ? decodeURIComponent(value.split('=').slice(1).join('=')) : '';
	}

	function progressText(task) {
		var progress = task.progress || {};
		var parts = [];
		if (progress.current_exercise) parts.push(progress.current_exercise);
		if (progress.exercises_done != null) {
			parts.push(progress.exercises_done + '/' + (progress.exercises_total || '?') + ' exercises');
		}
		if (progress.submissions_done != null) {
			parts.push(progress.submissions_done + '/' + (progress.submissions_total || '?') + ' submissions');
		}
		if (progress.phase) parts.push(progress.phase);
		return parts.join(' · ') || '-';
	}

	function cancelTask(taskId) {
		if (!window.confirm('Request cancellation? A stuck active thread may still require a Celery worker restart.')) return;
		var body = new FormData();
		body.append('cancel_task', taskId);
		fetch(url, {
			method: 'POST',
			body: body,
			headers: {
				'X-Requested-With': 'XMLHttpRequest',
				'X-CSRFToken': csrfToken()
			}
		}).then(function (response) { return response.json(); })
			.then(render)
			.catch(function (error) {
				render({status: 'failed', error: error.message, tasks: []});
			});
	}

	function render(data) {
		var status = document.getElementById('courseTasksStatus');
		var table = document.getElementById('courseTasksTable');
		var body = table.querySelector('tbody');
		body.textContent = '';
		if (data.status === 'pending') {
			status.textContent = 'Inspecting workers in Celery…';
			table.style.display = 'none';
			return;
		}
		status.textContent = data.error || 'Updated just now.';
		table.style.display = '';
		if (!data.tasks || !data.tasks.length) {
			var empty = document.createElement('tr');
			var cell = document.createElement('td');
			cell.colSpan = 6;
			cell.textContent = 'No active, reserved, or scheduled tasks.';
			empty.appendChild(cell);
			body.appendChild(empty);
			return;
		}
		data.tasks.forEach(function (task) {
			var row = document.createElement('tr');
			var stale = (task.idle_seconds || 0) > 900;
			if (task.duplicate_count > 1 || stale) row.style.background = '#fff0db';
			var values = [task.state, task.name || '-', progressText(task), task.worker || '-', task.duplicate_count || 1];
			values.forEach(function (value) {
				var cell = document.createElement('td');
				cell.textContent = value;
				row.appendChild(cell);
			});
			var actionCell = document.createElement('td');
			if (stale) {
				var warning = document.createElement('small');
				warning.textContent = 'No progress for ' + Math.floor(task.idle_seconds / 60) + ' min. ';
				actionCell.appendChild(warning);
			}
			if (task.id) {
				var cancel = document.createElement('button');
				cancel.type = 'button';
				cancel.className = 'secondary outline';
				cancel.textContent = task.cancellation_requested ? 'Cancellation requested' : 'Request cancel';
				cancel.disabled = !!task.cancellation_requested;
				cancel.addEventListener('click', function () { cancelTask(task.id); });
				actionCell.appendChild(cancel);
			}
			row.appendChild(actionCell);
			body.appendChild(row);
		});
	}

	function poll(queueInspection) {
		if (requestPending) return;
		requestPending = true;
		fetch(url, {
			method: queueInspection ? 'POST' : 'GET',
			headers: {
				'X-Requested-With': 'XMLHttpRequest',
				'X-CSRFToken': csrfToken()
			}
		}).then(function (response) {
			return response.json();
		}).then(render).catch(function (error) {
			render({status: 'failed', error: error.message, tasks: []});
		}).finally(function () {
			requestPending = false;
		});
	}

	openButton.addEventListener('click', function () {
		dialog.showModal();
		poll(true);
		timer = window.setInterval(function () {
			poll(false);
			window.setTimeout(function () { poll(true); }, 250);
		}, 5000);
	});
	if (closeButton) {
		closeButton.addEventListener('click', function () { dialog.close(); });
	}
	dialog.addEventListener('close', function () {
		if (timer) window.clearInterval(timer);
		timer = null;
	});
	dialog.addEventListener('click', function (event) {
		if (event.target === dialog) dialog.close();
	});
}());
